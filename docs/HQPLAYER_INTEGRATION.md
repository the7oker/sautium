# HQPlayer Desktop 5 / 6 and HQPlayer Embedded Integration

## Overview

Integration with the HQPlayer Control API for playback control and status
monitoring. Supports **HQPlayer Desktop 5 and 6** and **HQPlayer Embedded 6** — the
XML-over-TCP control protocol is the same across them (forward-compatible between the
Desktop releases, and Embedded speaks it unchanged: verified 2026-09-27 against
Embedded 6 / engine 6.2.3 on HQPlayer OS, Raspberry Pi 5), and Sautium discovers all
DSP options (filters, shapers, modes, rates) dynamically at runtime, so the same code
drives any of them with no version switch — but for the one request 6 added that the
node sends, `<LibraryGetHash/>`: an HQPlayer 5 is never asked it (`hqp_library.speaks_5`,
the major of its `<GetInfo version>`, since 2026-12-02; before it an HQPlayer 5 got no
registry row and was called "not answering"). What differs between an HQPlayer on this
machine and one on another box is how a track reaches it — see "Where HQPlayer runs".

**Status** (2026-11-18): in daily use as one of the node's outputs — § "Shipped since the first iteration"

## Architecture

### Protocol
- **Type**: XML over TCP
- **Port**: 4321 (default)
- **Authentication**: Not required for basic commands (optional for advanced features)

### SDK Version
Based on Signalyst's HQPlayer Control SDK (`hqp-control-*-src`, obtained from
Signalyst — not vendored here). Both SDK generations are supported:
- **HQP5**: engine version 5.29.2 (hqp-control 5.29.2)
- **HQP6**: SDK 6.0.1 (hqp-control 6.0.1)

HQPlayer 6's control protocol is 5's with additions (`LibraryGetHash`, the junk filters
in place of the 20 kHz switch, a filter's `description`, Status readings), so a single
client implementation talks to either version: of the additions found in the two SDKs'
`ControlInterface.hpp` (5.29.2 → 6.0.1) the node sends only `<LibraryGetHash/>`, and never
to an HQPlayer 5 (`hqp_library.speaks_5`, since
2026-12-02); the readings are read as absent where a build does not send them.

### Tested Configuration
- **HQPlayer**: Desktop 6 — the daily configuration as of 2026-09-21;
  Desktop 5.16.3 (Engine 5.34.14) also tested, same client
- **Platform**: Windows (the daily Desktop 6); Linux (Desktop 6.2.1 on a
  Raspberry Pi, read 2026-11-30); macOS (Desktop 5.17.3, read 2026-12-02)
- **Connection**: from a node on the same machine (a launcher, or Docker
  through `host.docker.internal`) and from another machine on the LAN
- **HQPlayer Embedded 6** (engine 6.2.3, HQPlayer OS image on a Raspberry Pi 5,
  reached by LAN address from the Docker node): control protocol, status and the
  DSP lists verified 2026-09-27; streaming passed live the same day (album
  playback, gapless advance, seek, transport, tracking; a backend restart
  mid-album and an HQPlayer power cycle both recovered). A mount mode — the
  box reading a Windows share of the library through HQPlayer OS's
  NetworkMounts — passed too and was retired 2026-09-28: the same bytes for
  an extra setup on the HQPlayer side

### Additions of recent builds
Two fields Sautium uses when present. Both are read opportunistically and absent on
older builds — the integration works unchanged without them.

- **Per-filter `description`** (HQPlayer 6) — HQPlayer's own line for each filter in
  the discovery response: on 6.2.3 its technical rating, focus and ratio ("4/5 space ⥣
  Any"); `<GetShapers/>` names a modulator's generation the same way ("Gen7"). Sautium
  surfaces the filter's live in the HQPlayer settings screen and passes it to the AI
  assistant, so filter choices are explained in the player's own words.
- **`process_speed` in Status** (since 5.17.0, March 2026, not only HQPlayer 6;
  5.17.0 computed it wrongly for a DSD source, fixed in the next release) —
  processing speed over playback speed, a running average of the last processing
  units (Jussi Laako; Signalyst publishes no definition). What the DSP load
  measurements are made of (§ "DSP load").

## Files

### Core Implementation
- `backend/hqplayer_client.py` - Main client library
  - `HQPlayerClient` class - Core API client
  - `HQPlayerConnection` context manager
  - Helper functions for URI conversion and time formatting

### Testing
- the assistant tools (`hqplayer_get_status`, `hqplayer_get_settings`, …)
  against a running HQPlayer that is the selected output; `GET
  /api/hqplayer/state` (`connected`) and the HQPlayer row of the More drawer
  report the connection state

### SDK Reference
- HQPlayer Control SDK (`hqp-control-*-src`, C++) — Signalyst's reference code,
  available from https://www.signalyst.com/; it is not linked into Sautium

## Features Implemented

A command returns True only when HQPlayer took it: `result="OK"` or a bare
element — the one rule the error ring reads (`CommandOutcome.failed`,
`_accepted`); `play`, `select_track` and `playlist_add` ask for an explicit
OK — and `refusal()` gives HQPlayer's reason.
Desktop 6.2.3 answers `<Volume result="Error" />` while its volume is fixed, and
HQPlayer 6 refuses every state change of an unauthenticated client while it has
no internet access ("not authenticated and no internet access").

### ✅ Playback Control
- `play()` - Start playback
- `pause()` - Pause playback
- `stop()` - Stop playback
- `next()` - Next track
- `previous()` - Previous track
- `seek(position)` - Seek to position in seconds
- `select_track(index)` - Select track by playlist index. A STOPPED HQPlayer
  starts playing it (its log: "GoTo 1", then "Play (1/0)"; Desktop 6.2.4,
  2026-10-11), so nothing sends it just to ready a slot: a queue rebuilt
  while stopped leaves the slot to the play press

### ✅ Volume Control
- `set_volume(value)` - Set volume level, in dB as it stands. A number somebody
  named (`POST /api/player/volume`: the assistant's `hqplayer_set_volume`) is held
  against `volume_range()` first (since 2026-12-23, B-605): outside it — "volume 30"
  went out as +30 dB — or above 0 dB where no range is given, it is refused in words
  that name the range (`volume_refused`), nothing sent
- `volume_up()` - Increase volume
- `volume_down()` - Decrease volume
- `volume_range()` - `{min, max, enabled, adaptive}`: `<VolumeRange min="-60" max="0"
  enabled="1" adaptive="1"/>` on Desktop 6.2.3; `enabled` is false when the volume is
  fixed on the output — and when the attribute is missing, as Signalyst's own client
  reads it. `None` for a refusal or an answer without `min`/`max`: nothing may lower
  the volume by a range HQPlayer did not give. The benchmark lowers HQPlayer to `min`
  (§ "DSP load"); the HQPlayer screen's ±1 dB steps stay within `min`…`max` (never
  above 0 dB when there is no range) and rest while `enabled` is false — Direct SDM
  holds PCM at −3 dB (Desktop 6.2.3)
- `volume_refusal()` - why a volume command was not taken: after a bare Error —
  what a fixed volume answers — `VolumeRange` is asked and a fixed one named
  (`VOLUME_FIXED`); HQPlayer's own words, or a lost connection, stand as
  `refusal()` gives them

### ✅ Playlist Management
- `playlist_add(uri, clear, queued)` - Add track to playlist
- `playlist_clear()` - Clear playlist
- `playlist_remove(index)` - Remove track by index

### ✅ Status & Information
- `get_status()` - Get current playback status
  - State (stopped/playing/paused)
  - Track index and ID
  - Position and length
  - Volume level
  - Metadata (artist, album, song, genre)
  - The SOURCE HQPlayer decodes, from the `<metadata>` child while something
    plays (`samplerate`, `bits`, `channels`, `sdm`; it also carries `float`,
    `bitrate`, `uri`, `gain`): `src_rate`, `src_bits`, `src_channels`,
    `src_sdm`, None while stopped — `src_rate` rides the player status
    since 2026-12-05, for the HQPlayer screen's filter slot in use.
    `active_rate`, `active_bits` and
    `active_channels` are the OUTPUT — 11 289 600 Hz, 1 bit, 2 channels at
    DSD256 (read 2026-10-02); `active_rate` is 0 while stopped (Desktop
    6.1.1, the probe of 2026-10-11). It rides the player status since
    2026-12-20 while HQPlayer gives one (B-522): the HQPlayer screen names
    it as plain text before the Rate picker while the picker's Auto is set
    and a track plays or is paused, kept current in place by each status
  - `process_speed` - processing speed over playback speed (since 5.17.0;
    `None` when HQPlayer does not report it)
  - `input_fill` / `output_fill` - the engine's input and output buffer fill
    (the SDK's `statusIO`): fractions of the buffer, 0.0 while stopped; measured
    on Desktop 6.2.3 playing a local file at DSD256 (2026-10-02): `output_fill`
    0.98–1.0 and `process_speed` 2.3–3.0, `input_fill` **-1** — a file HQPlayer
    opens itself has no input buffer; `tracks_total` - the playlist's
    length, 0 while stopped whatever it holds (Desktop 6.1.1 to 6.3.3, read
    2026-10-11 to 2026-10-21), `active_mode` / `active_filter` / `active_shaper` / `active_rate` -
    what the engine runs right now, by name (read since 2026-10-02 for the
    playback trace; `active_mode` rides the player status since 2026-10-07,
    for the peak meter's SDM arc, and since 2026-10-22, in SDM mode, what the
    published atlas says of `active_shaper` at `active_rate` near full scale
    as `sdm_room` — `{room, modulator, rate}`, `room` "advised", "holds" or
    null, none while HQPlayer names no modulator or rate (§ "The peak
    meter"); `<Status>` carries more still:
    `track_serial`, `transport_serial`, `queued`)
  - HQPlayer 6's further readings (since 2026-10-11, `STATUS_READINGS`):
    `apod` (the Apod counter of the track playing), `active_bits` and
    `active_channels` (the OUTPUT), `output_delay` (in seconds — HQPlayer
    reports microseconds, the SDK's `output_delay_us`), `display_position`,
    `correction`, `filter_20k`, `filter_junk`; `None` from a build that does
    not report them. They ride the player status while HQPlayer gives them;
    no screen shows them
  - `limited` - HQPlayer's "Limited" counter (`<Status clips>`): how often
    its soft-knee limiter acted because the OUTPUT would have passed 0 dB
    (manual 6 §2.5: the threshold depends on the filter and the oversampling
    ratio). HQPlayer starts it again at every volume change (Desktop 6.2.3,
    2026-10-07), so it speaks of the volume set now. Read since 2026-10-07
    and carried on the player status as `limited`; `None` when HQPlayer does
    not report it
  - `track_gain` - the adaptive gain HQPlayer applies to the track
    (`<metadata gain>`, dB): −9.68 on a loud master with adaptive gain on, 0
    with it off; with the volume, what stands ahead of the limiter
- `configuration_get()` / `configuration_list()` - HQPlayer's configuration
  profiles (its own saved setups, output device included): the active one's
  name (`<ConfigurationGet value>`), and the list with `active`
  (`<ConfigurationList active><ConfigurationItem name/>…`). Unauthenticated;
  switching one (`ConfigurationLoad`) needs an authenticated session and is
  never sent. Since 2026-11-17 the HQPlayer output reads the active name
  after the poller's first answer following the attach, and again after an
  event that may have changed it — HQPlayer back after a restart (a profile
  load restarts Embedded's daemon), or what its Status says it runs
  (`active_mode`, `active_filter`, `active_shaper`, `active_rate`) moving; a
  profile that changes none of those (the output device alone) waits for
  the next such event. Get first, the list's `active` when Get gave none
  (never after a Get left unanswered), in a block of questions of its own:
  a silence there is no miss of HQPlayer's and ends none of the tick's
  questions; an ask left unanswered keeps the name held until the next event
  (HQPlayer busy at a start), and after a second silence in a row since it
  last came back the HQPlayer is taken for a build that ignores the call and
  no name is shown. One that answers with
  neither name (5.x, Embedded's older builds, a refusal) or ignores the call
  is asked again only when it comes back. The name rides the player status
  as `configuration` while HQPlayer names one, and the HQPlayer screen shows
  it as the row "Profile · {name}" under the connection, kept in place; no
  row while HQPlayer names none.
- `get_info()` - Get HQPlayer info
  - Product name
  - Version
  - Platform
  - Engine version

### In the client, not exposed
Methods `hqplayer_client.py` implements and nothing calls — no route, no
assistant tool, no control in the Web UI (as of 2026-11-18):
- `forward()` / `backward()` - Fast forward, rewind
- `volume_mute()` - Toggle mute — a toggle whose state neither `<State/>` nor
  `<Status/>` reports, which is why nothing trusts it with the owner's ears
- `set_repeat(mode)` - Repeat mode (NONE/SINGLE/ALL)
- `set_random(enabled)` - Shuffle
- `get_inputs()` - Available input devices (there is no `set_input`)
- `set_adaptive_volume(enabled)` - adaptive volume on/off (State `adaptive`;
  since 2026-10-11)

### ✅ DSP Settings & Control
- The list getters (`get_modes`, `get_filters`, `get_shapers`, `get_rates`,
  `get_inputs`, `matrix_list_profiles`) return `None` for a list HQPlayer did
  not give — a refusal, another element, a lost or silent connection — and
  `[]` only for one it answered empty (since 2026-10-11). `GET
  /api/hqplayer/state` names the missing ones in `missing` (their keys null)
  and the HQPlayer screen keeps their pickers shut; the assistant is told; a
  benchmark neither starts nor plans on one
- `get_modes()` / `set_mode(index)` - Output mode (PCM/DSD)
  - Example modes: [source], PCM, SDM (DSD)
- `get_filters()` / `set_filter(index, index_1x)` - Audio filters (PCM and SDM)
  - as many as HQPlayer lists — 67 in PCM mode and 77 in SDM mode on engine
    6.2.3: IIR, FIR, poly-sinc, sinc, closed-form, etc.
  - Separate 1x filter for PCM
  - `parsed` - the description read (`parse_filter_description`): rating,
    the focus words in HQPlayer's order, ratio class, `up`, and the mode by
    its arrow. One filter's two descriptions need not agree: 6.2.4 orders
    poly-sinc-short-lp's focus words one way in PCM and the other in SDM,
    gives poly-sinc-xtr-short-lp/-mp "timbre" in PCM and "timbre, transients"
    in SDM, and poly-sinc-mqa/mp3-lp/-mp "Int up" in PCM and "Any" in SDM.
    `None` for no description (HQPlayer 5) or a shape not read here — the raw
    line stays, and the shape is logged once
- `get_shapers()` / `set_shaping(index)` - Noise shaping/dither
  - 36 modulators in SDM mode on engine 6.2.3 (DSD5, ASDM5, ASDM7, …), ten
    dithers and noise shapers in PCM mode
  - `parsed` - a modulator's generation (`Gen7` → `{"generation": 7}`);
    `None` for a dither
- `get_rates()` / `set_rate(index)` - Output sample rate
  - what the output offers, by mode and DAC: one Desktop 5 reported 20 in
    SDM mode, 2.048 MHz to 98.304 MHz (DSD64 … DSD2048 and the 48 kHz and
    32 kHz families)
- `set_convolution(enabled)` - Convolution engine on/off — reached through
  the assistant (`hqplayer_set_convolution`), as the last of `DSP_KNOBS` on
  the DSP change path (`convolution` of `POST /api/hqplayer/config`); the Web
  UI has no control for it
- `matrix_list_profiles()` / `matrix_get_profile()` / `matrix_set_profile(name)`
  - HQPlayer's saved Matrix Processor profiles, by name: picked on the
  HQPlayer screen and by the assistant (`hqplayer_list_matrix_profiles`,
  `hqplayer_get_matrix_profile`, `hqplayer_set_matrix_profile`). Sautium also
  writes matrix material: `backend/eq_generator.py` gives a parametric EQ as
  HQPlayer's inline `iir:` plugin text, pasted into the Matrix Processor's
  Process field — the assistant's `generate_eq_preset` (until 2026-12-23 a
  file in Room EQ Wizard's format, which no chat could hand over)
- Mode and rate change only from the HQPlayer screen (`POST
  /api/hqplayer/config`): no assistant tool sets them (as of 2026-12-05)
- `apply_settings(mode, rate, filter, filter1x, shaper, matrix_profile, convolution)` - any
  subset, one Set* command each, in the order HQPlayer needs (`DSP_KNOBS`: the
  mode decides which lists the indices after it point into); returns what was
  applied and each refusal in HQPlayer's words — the benchmark's.
  `hqp_backend.change_dsp` sends the same knobs in the same order and waits
  out each knob's build (below) — `POST /api/hqplayer/config` its mode,
  rate, shaper, matrix profile and convolution (a filter there is refused
  since 2026-12-05), `POST /api/hqplayer/filter` its filter; it takes a
  filter and a shaper by name and sends the index HQPlayer's list gives
  that name right before the Set* (since 2026-11-08: an index is a place in
  the current mode's list, and the list moves between modes and builds); a
  filter both slots already hold (State's `filterNx` and `filter1x`, as
  HQPlayer reports them) is taken as it stands, no SetFilter sent —
  HQPlayer would only build it again. `/filter` (since 2026-12-05)
  sets one slot or both: HQPlayer has no command for one slot, so the
  change sends the other's filter as State reports it in its own command
  sequence, and with the 1x slot unset (`filter1x="-1"`) an Nx pick is sent
  as `value` alone, as HQPlayer's SDK sends it — what HQPlayer then does to
  the 1x slot has not been measured (the benchmark's put-back sends the
  unset 1x as `value1x="-1"` instead). With no slot named (a favourite, the
  assistant told none) it is the slot in use — the one the source HQPlayer
  plays runs, else the one of the file the queue rests on; both when
  nothing plays or waits, or what does says its rate only once it plays (a
  stream) — and the answer says which (`slot`, `by`)
- `get_state()` - the selection as indices into the current mode's lists, plus
  `filterNx` (the Nx slot `SetFilter value` sets) and `filter1x` (its 1x
  slot), both reported at once after the SetFilter's answer; `filter` is the
  filter the engine RUNS — the 1x slot while a 44.1 kHz source plays — and
  moves to a pick only once the engine has swapped to it (half a second
  after the answer in PCM on Desktop 6.3.1, measured 2026-11-08), so what is
  set is read from the slots, never from `filter`; `slots_reported` (whether
  HQPlayer gave the slots: without them, HQPlayer 5, `filterNx` is a copy of
  the running `filter`); `adaptive`,
  `matrix_profile`, `volume`, and since 2026-10-11 `filter_20k`,
  `filter_junk`, `random`, `repeat` (`None` from a build that does not report
  them); no mute flag. HQPlayer keeps one selection per mode (its `settings.xml`
  `<defaults>` hold `filter`/`filter1x`/`dither`/`samplerate` for PCM and
  `oversampling`/`oversampling1x`/`modulator`/`bitrate` for SDM, and `mode`:
  -1 [source], 0 PCM, 1 SDM). The file holds each list item's `value`, never
  its index — State and the `Set*` commands speak indices, so the two meet
  only through the lists (proved both ways on Desktop 6.3.0, 2026-12-07);
  rates are in Hz, and with Adaptive rate on `samplerate` is the window's
  "Limit". `GetModes` lists only the modes the output takes (no SDM on a
  WASAPI endpoint without DSD), and a `SetMode` while stopped loads that
  mode's `<defaults>` selection at once

### The atlas: measured facts of filters and modulators (since 2026-10-17)
`backend/hqp_atlas.py` reads Sautium's measurements of HQPlayer's filters and
modulators, the atlas, and words each fact for the HQPlayer screen's pickers
and a card per name: HQPlayer's own facts from its live lists (the rating, the
focus words in HQPlayer's order, the ratio class, a modulator's generation)
and, while the node holds an atlas file, the measured ones. It reads the file
shipped beside it (`backend/hqp_atlas.json`, in the tree since the atlas's
first release, 2026-11-19) or, only while none is shipped, the node's own copy at
`HQP_ATLAS_OVERLAY`: on Docker `./data/atlas/hqp_atlas.json`, mounted
read-only at `/app/data/atlas/` (a directory, so a node without the file gets
an empty folder, never a directory named like the file); under the launcher
`<data dir>/hqp_atlas.json`. The node's copy stays on the node: no backup,
share export, sync or support bundle carries it. The file is read whole and
checked against the shape the module reads; one that breaks it is refused
whole, logged in one line that names a place in the file and never a value,
and the pickers keep HQPlayer's own facts. A changed file is read again on the
next read; no restart. Since 2026-10-21 that holds for a rewrite of the same
size within one grain of the filesystem's clock too: a file whose time is less
than two seconds before its last read, or after it, is compared by its bytes.

The shipped file comes from the atlas's published set alone, by
`scripts/sync-atlas.sh` (since 2026-10-22): sautium-private's
`atlas/v1/public/app/hqp-atlas.json` (`SAUTIUM_PRIVATE_DIR`, by default the
repository's sibling) becomes `backend/hqp_atlas.json`, and
`backend/hqp_atlas.version.json` beside it names the set — the dataset, its
schema, the manifest's sha256 and the copied file's, the commit the manifest
names its code by, its dated releases. Every file of `public/` must be the one
its `manifest.json` lists, by size and sha256; a file or a link it does not
list or a listed one missing or different, a set without the app subset (no
release dated), a subset this module would refuse, or one whose releases are
not each dated as the manifest dates them (an entry without a published date
among them) refuses the sync, and nothing is written; the bytes checked are
the bytes copied, and each file is replaced whole, the data first (a version
file is the data's when its `app_sha256` is). It publishes nothing by itself:
a release's commit carries both files, in the tree and in an image since the
first, 2026-11-19.

The atlas data in the shipped file — Sautium's measurements and the curated
words that are part of the dataset, such as the notes and the stated
purposes — is licensed under Creative Commons Attribution 4.0 International
(CC BY 4.0, https://creativecommons.org/licenses/by/4.0/), as the atlas's
method page states. Attribute it as "Sautium HQPlayer atlas,
https://sautium.net/hqplayer/atlas/, CC BY 4.0". Quotations, HQPlayer's names
and descriptions and the manual's marks belong to their authors; where a
source licenses its copies, its Sources line names that licence (Roon
Community's posts: CC BY-NC-SA 3.0). The code that reads the file is under
this repository's `LICENSE`.

The HQPlayer screen's own read, `GET /api/hqplayer/state?dsp=1`, joins it by
name in HQPlayer's order: each row of the filter and shaper lists gains
`facts` (its chips, the rating tag, a caption, a twin's line, an identical
group's bracket, whether it has a card), and while the node holds an atlas
file `atlas` carries the sheets' head lines and where the file was read from
— without a file there is no `atlas` key and `facts` are HQPlayer's alone.
A twin's line names the relation and, for a group compared sample by
sample, the output rates its comparisons went into ("Same output as sinc-Mx
(bit for bit, compared into 705.6k and 768k)"), none when the file holds no
comparison for it; a same-figures twin's says "within the measurement's
precision". The group's say stands on its card, which names any group
without a say by its members alone (since 2026-10-23).
A card's Sources print each source it cites that was re-read in full — who,
where, the date, its quote — and, for a source whose terms license its copies
(Roon's posts: CC BY-NC-SA 3.0), the licence after the date as the site prints
it, linked to the licence's text on the screen and its address written out in
the assistant's words (since 2026-10-26). Where the file holds a source's
address, its "where" links to the post or page itself, as the site's source
items do, and the assistant's words write that address out too (since
2026-10-27, Creative Commons' attribution practice; CC BY-NC-SA 3.0 §4(d)).
A file's releases are per engine and family — the filters' PCM, the
modulators' SDM — and a shipped file holds the dated ones alone. Each sheet
is shown the newest engine of HQPlayer's own major that holds its family's
release, not newer than HQPlayer's (else the oldest), and its head names that
engine. A sheet whose family no engine holds — or, where the file holds
HQPlayer's major, no engine of that major — gets no head line, and its rows
and cards are HQPlayer's alone, never "not measured" (since 2026-10-20). The
filters HQPlayer lists in SDM mode alone go with the filter sheet's family,
PCM. An HQPlayer of a major the file holds no engine of, or one that reports
no engine, is shown no engine's facts on a sheet whose family some engine
holds: its head and cards name the newest engine that holds the family and
the one HQPlayer runs, or that it reports none; its rows are HQPlayer's own,
focus words included, and no row or card says "not measured" (since
2026-10-20). The list's mode is its filters' own arrow (⥮ PCM, ⥣ SDM), else
the mode HQPlayer runs (HQPlayer 5 describes nothing); a PCM shapers list is
dithers, which the atlas holds none of. A name's card is `GET
/api/hqplayer/facts?kind=filter|modulator&name=`, read from HQPlayer's list
as the screen reads it: 404 for a name it does not list now (a modulator only
while its list is SDM's), 409 while the output is lent or HQPlayer builds,
503 when it cannot be reached. The plain state carries no facts.

The screen draws them as given (since 2026-10-17): each row of the filter
sheet, and in SDM of the modulator sheet (the Modulator knob opens the
filter sheet's frame; a PCM dither keeps the plain picker), shows its chips,
the focus words, the rating tag, the caption and a twin's line under its
name; the sheet opens with the atlas's head lines; an identical group of
three or more gets one head above each run of its members; ⓘ opens the
name's card over the sheet (layer 210). The Filter row's hint shows the
active filter's facts in place of HQPlayer's raw line. A number is drawn
from its token in `<data value>`, a leading hyphen-minus as the minus sign.

The assistant reads it through six tools of its own (since 2026-10-20,
`backend/hqp_assistant.py`: their table and every word they say), one route
for both of its tool surfaces, `GET /api/hqplayer/assistant/{tool}`: it
refuses while another output is chosen, the output is lent or HQPlayer
builds; otherwise it asks HQPlayer one block of questions on its link, which
a silence or a build HQPlayer did not finish does not stop, and reads the
atlas as the site published it — the shipped file alone, never the node's own
copy, and of it only the releases that have a date. Before publication a tool
gives HQPlayer's own facts and this host's speeds, and says that nothing is
published. `hqplayer_filter_facts` and `hqplayer_compare` check a filter's
rates where `hqplayer_set_filter` would set it told no slot (since
2026-12-05): the slot in use, the other as State reports it — both when none
is — and name that slot and why as its answer does. Set in one slot, a filter
is checked on the tracks that slot runs alone, and the other slot's tracks in
the queue are said in one line, unchecked, even where the slot checked has
nothing to say; an HQPlayer that reports no slots (5) is named none, its one
filter checked on every track.

The module also holds the node's one rate namer (since 2026-10-17):
`hqp_atlas.rate_name` names a rate HQPlayer reports as the screen's
`fmtRateLabel` does — kHz up to 768 kHz, a DSD rate as "DSD256" or "DSD512
(48k)", anything else in MHz. The benchmark's point labels (the run's
progress), a verdict's DSP line, the assistant's lists of rates and, since
2026-10-21, a modulator's rates on its card and its row use it — never with
the source beside a rate: a file's rate is a DSD rate of its source's family,
which the name says. The atlas's own rates — a measured context's, a twin's
comparisons' (since 2026-10-23) — are written as its pages write them
("44.1k → 705.6k", "705.6k").

### Answers: `result` and HQPlayer's reason
Setters and transport commands echo their element with `result="OK"` or
`result="Error"`, and on an error the element's TEXT is HQPlayer's reason —
`<Play result="Error">Empty transport</Play>`. Queries carry no `result`, and
some setters answer with a bare element, which is acceptance; only an explicit
`Error` is a refusal. The Signalyst SDK's own client reads that text at the
start tag, where Qt's stream reader holds none, so SDK-based controllers never
show it; `hqplayer_client` parses the whole line and keeps it (since
2026-10-02): every command leaves a `CommandOutcome`, a refusal is
`last_error` on the client (`refusal()` words it), and every failure — a
refusal, a dropped connection (`command="<connection>"`, `during` naming the
command it carried), a `Status`/`State` that did not parse — lands in one ring
of 50 shared by all client instances (`HQPlayerClient.last_errors()`, paths
cut to their last two components). The DSP screen's `/config`, the
assistant's HQPlayer tools and the playback backend's warnings quote it.
An answer is read as leniently on this connection as the library's is
(`hqplayer_client.read_xml`, the one parser of HQPlayer's XML, since
2026-12-23): a tag's byte that is no UTF-8 reads as U+FFFD, a control
character — raw or as a reference (`&#1;`) — as a space, and neither costs
the answer or the connection. A `Status` field that does not read is that
field unknown, the rest standing (a state that does not is one the SDK does
not name: no verdict on it).
HQPlayer logs the same reason on its side as `clControlThread::ParseMsg():
<reason>`. A `PlaylistAdd` of a file HQPlayer cannot open may still answer OK
and add nothing (seen on the Pi, 2026-09-27); its log then names the file in
`clPlaylist::AddURI("<uri>"): <reason>`.

### One link per HQPlayer (since 2026-10-12)
Everything this node says to an HQPlayer goes through that HQPlayer's link
(`backend/playback/hqp_link.py`), one per `hqp_library.address_key`, so this
machine's aliases are one link: the status poller, the commands, the
HQPlayer screen's reads, the play gate's probe, the library's hash and
listing, the in-process assistant's questions, and putting back a benchmark
run cut short. A link owns one connection, taken by each request for itself
in the order they came — a question goes between the requests of a command
sequence — so at most one request of this node is outstanding at HQPlayer,
an add whose answer it owes aside (below) (its one control thread answers in
order anyway; two connections only sent requests into each other's
silences). After a command a silence may follow
— one that may set off a build, a Stop, a PlaylistClear — the connection
passes to the sequence's next request or to a Status the link holds itself,
so that silence never falls on a question with a short wait — the request
it passes to waits as that command may make it: watched up to the build
limit after one that may set off a build, up to `STOP_ANSWER_S` after a
Stop or a PlaylistClear, past which HQPlayer is not answering (said before
the connection goes to anyone else); a request
HQPlayer leaves unanswered, with no build of ours behind the silence, ends
its sequence or question block — the rest is refused, never sent into the
same silence. What a request came to (its refusal, its silence) is the
thread's that sent it, read in the same call. It also owns the command
lock (one command sequence at a time, in the order they came; a person's
command is refused while HQPlayer builds or answers nothing past a short
silence's wait), the build watch (below), the intent clock — the order of
intents is the order of the asks (since 2026-10-14): each takes the next
number as it is asked and holds once its command sequence has the command
lock, so one the lock refuses as busy supersedes nothing (one refused at its
first request, the lock its own, keeps its number: an older word never beats
the person's newer one, and the route says the word did not go); a new queue
and a rebuild hold from their ask — a play press's hand-over is cut short at
its next add — and are withdrawn if the lock then refuses them, or the
hand-over fails before it holds (making its URIs): the hand-over owns its
number (`HqpBackend._handing`). An item left for later (a start that met a
build, a play press's starts and its hand-over, the resume after a DSP
change, the knobs after a build, a benchmark run's owed put-back, the Stop a
switch away owes) is dropped at its send once a newer intent of a kind that
supersedes it holds (`SUPERSEDED_BY`) or its queue was replaced — and the
Stop every switch away owes (the late Stop, below). Picking another HQPlayer
retires the link of the one picked before — no other: a library read of a
third box goes on — the Stop it owes still goes (only while it plays or
pauses an entry of ours), everything else gives up, then it closes; picking
the same HQPlayer again keeps its link and its build watched, and the link
dials the alias picked last (on a Docker node the host's address, not a
loopback that reaches nothing — the meter follows it). While the benchmark
holds the output the link is lent — before the backend is detached, so what
it still sends (a play press's hand-over) is refused at its next request: a
request already sent is answered first (the lend waits for it, a connection
kept for a sequence's next request let go), then nothing of it goes out, and
a person's command meanwhile (the HQPlayer screen's DSP change, the volume)
is refused with 409 naming the job. The node stop closes every link first
(`hqp_link.close_all`): its waiters and owed items give up at once, and
every wait on HQPlayer — a read, a connect, the meter's session included —
is woken through its wake channel and closes its own socket (since
2026-10-13). A socket closed by a thread that does not read it raced the one
that does: CPython reads the descriptor, lets the GIL go, then polls it, so
a close in between left the reader polling a number that was free or already
another socket's — and a close does not wake a poll on macOS. Each wait
watches its socket and a socketpair together (`hqplayer_client.Waker`,
`wait_on`, through the selectors module's default, never `select.select`,
which refuses a descriptor past 1023); a wake-up given before the wait began
is not lost. A benchmark cancel wakes the run's read the same way. A request
that holds the connection outside any wait when its link closes — between
its answer and its end — closes the socket itself as it lets the connection
go. A connect to a name looks the name up on a helper thread the same wait
watches (getaddrinfo can be neither woken nor bounded: a `.local` HQPlayer
switched off took the resolver seconds, and held the node stop with it), so
a close or the connect's own bound ends the lookup too; an address is
dialled as it is.

**An add HQPlayer owes** (since 2026-10-31). HQPlayer opens what a
`PlaylistAdd` names before it adds it — a stream it fetches, a file on a
drive spinning up — and holds that request alone while it answers the
others. An add given up on after its wait was taken for lost: the reconverge
read a playlist without it and sent it again, nine times in 45 s, and
HQPlayer carried out every copy (live). The link now keeps such a request's
connection and reads its answer there, on a thread of its own, with no limit
of the node's (`HqpLink.owe`, `_Owed`): the add is owed until HQPlayer
answers — taken, or refused in its words, a gap of this output as one
refused in its batch is — or the connection ends (closed, reset, a dead peer
found by its keepalive; one read of the playlist then decides whether it was
taken). While it is owed nothing changes HQPlayer's playlist: the hand-over
stops at it, the mirror is lost to it (a playlist read without it is no edit
made elsewhere), the reconverge waits for its answer, a new queue or a clear
is refused at once, before its Stop (409, `Owed`), and a play press waits
for the answer in the node before it hands the queue over. An HQPlayer that
neither answers nor closes keeps it owed: the diagnostics
(`/api/player/diagnostics/hqplayer`, `owed`) and each attempt's context name
the entry and since when.

**What the node keeps open at an HQPlayer it does not play to** (since
2026-12-02). Switched away from, the link sends the Stop it owes
and then lets its request connection go: the master had held its connection
open a whole evening after its output moved to a phone. The one connection
that stays is to the HQPlayer the node drives **on this machine**: a watch
(`hqp_link._Watch`, held by `hqp_here.follow` while the node's output is
elsewhere) that sends `<Status subscribe="1"/>` and nothing more, and reads
what HQPlayer pushes — so the node's background work waits while HQPlayer
plays for Roon, HQPlayer Client or another node, as it does for the node's own
listen. HQPlayer's log shows it as one lasting control connection. A watch
that lost HQPlayer (refused, or taken and left unanswered, as a wedged
HQPlayer does) dials again at an event or after a pause growing from 15 s to
5 min, never at once. An HQPlayer on another machine is never watched, and
neither is one the node was never pointed at: to have the node wait for
Roon's plays through the HQPlayer on its machine, pick that HQPlayer once in
the Output picker.

### Builds: a DSP change waits one out (since 2026-10-11)
HQPlayer answers nothing on its control port while it builds a setting — a
filter, a modulator, a rate, and every start — and carries out what it was
sent meanwhile once it is done, in the order it came: a command given up on
is not withdrawn. Desktop 6.2.4 answers a `SetFilter` sent mid-play at once
and falls silent on the command after it; a PCM filter swaps without a
silence, an SDM one built for ten seconds on a laptop. It accepts and
starts new connections all through a build, and the meter's first frame
comes after the control port answers again — so neither can end the wait.
- **Waits by command.** A link's client waits for an answer as long as
  its command may take (`hqp_link._command_waits`, read when a link is
  made): 5 s for a query (4 s for the poller's),
  `STOP_ANSWER_S` (15 s) for a Stop and a PlaylistClear — the output's
  teardown: a second or two in PCM, about four with a matrix EQ on, up to
  about six in SDM at the highest rate with the longest filters; a
  short silence, never a build: a command behind it waits, and past it
  HQPlayer is "not answering" (people's commands refused with that line,
  questions go on until it answers) — and `BUILD_LIMIT_S` (10 min; the
  benchmark's own bound is a minute since 2026-11-22) for what may set off a build or meet
  one: the Set* commands, Play, SelectTrack, Seek, Next, Previous.
- **The build watch** (`hqp_link.BuildWatch`, one per link). An answer
  later than `BUILDING_AFTER_S` (1 s) is HQPlayer building: the player
  status carries `building` (since when, after which command), the status
  poller says the build instead of asking, and `GET /api/hqplayer/state`
  answers from the watch — the HQPlayer screen keeps what it read last and
  holds its controls, and a toast says "HQPlayer is building the filter" while
  it lasts (since 2026-11-14; a line on Now Playing before). Silent past
  this host's usual build — the longest start its Benchmark measured within
  a rate family on this engine and CUDA state, 20 s at least
  (`hqp_load.build_facts`) — the build is long here (since 2026-11-25):
  the poller, which waits on the watch, wakes once at that
  moment (a deadline of its own wait, never a page timer) and the status's
  `building` carries `long` — the usual build, what the Benchmark measured
  across rate families (the longest start, how long a slow start took once
  HQPlayer answered, how many, whether one ended HQPlayer) and, for a
  start, whose setting and source the held rate check names, whether it is
  across families and that setting's own answer here. The toast becomes a
  word the person may close: HQPlayer answers nothing until it is done,
  what such a build took here (only what was measured), to leave now
  restart HQPlayer and choose a lighter filter before Play (it comes back
  on the setting), and across families that Auto rate family avoids the
  build. A change's build names no setting: the held check reads the one
  it replaces until it is through. HQPlayer gone in a long build is said
  once (`build_lost`); nothing of a playback build is ledgered. Embedded,
  which answers through its builds, gets none of it: whether a change there
  waits for the build is not measured. The build
  ends where the late answer comes. Past `BUILD_LIMIT_S` it is
  `unfinished` — "HQPlayer did not finish building the filter — restart
  HQPlayer" — until HQPlayer answers a request again: only questions go
  then, with the back-off of an HQPlayer away, and while it takes the
  poller's connection and says nothing that stays the build's, never
  "disconnected"; an HQPlayer that refuses or drops the connection counts
  as away. A silence no build of this node's came
  before — HQPlayer taking the connection and answering nothing on its own —
  is neither: the status says "HQPlayer is not answering" (`not_answering`). A held
  answer whose connection breaks — HQPlayer closed it, restarted, or its
  machine stopped answering (keepalive; on Linux `TCP_USER_TIMEOUT` keeps
  the same 35 s bound for a command not yet acknowledged) — ends no build
  and is no `unfinished`: HQPlayer went away, the poller asks again, and its
  return is read as any other (its playlist checked; one that restarted has
  lost the mirror, and gets the queue back — below). Its statuses say so
  (`restarted`, since 2026-12-09, B-286) until it sounds or holds a track
  again, or holds the queue: the restart is no one's Stop — the play tracker
  holds the listen as a switch's carried one (its track played again, from
  where it was — the next Play's place — or the top, goes on with it;
  anything else ends it, never as a skip) and the end-of-queue archive takes no end there. An outage past
  the poller's failure threshold (`disconnected`, which the tracker never
  hears) is judged the same at the return: the listen open through it, its
  seconds HQPlayer's position — a play that sounded on is one listen. A
  listen ends as a skip only by the person's act.
- **People are refused, background work waits.** A command someone is
  waiting for — a play intent, a transport button, a queue edit, the radio
  start, a DSP change, the volume — is refused with 409 in the link's own
  words (`HqpLink.refuse`): building the filter (`Building`), a build it did
  not finish (restart HQPlayer), or not answering (`NotAnswering`). The
  output settings carry that line (`busy`), and both assistants' gates quote
  it, beside the benchmark's hold. The play gate's liveness probe
  (`HqpLink.probe`) is a question on the link: a command on its way is
  answered first, and its silence turning out a build is busy, never
  "offline"; so is a probe HQPlayer takes and leaves unanswered
  (`NotAnswering`, 409). It is asked of an HQPlayer attached from nothing
  too, before the attach (`hqp_backend.answers_the_gate`, since 2026-12-19,
  B-485): HQPlayer's attach never fails, so an HQPlayer that is off is no
  output to attach. An offline one refuses nothing a play route made: the
  tap's queue commits with no mirror and waits, nothing attached, for his
  next Play (`PlaybackManager.replace_queue`, `OutputDown`; the busy class
  above still refuses it, the queue as it was). HQPlayer stays the output
  picked the while: what its library holds counts as here
  (`active_hqp_endpoint`), and the benchmark or a comparison started then
  attaches it through the gate, nothing played (`attach_hqplayer`). Work no one waits for — a stream landing at the
  horizon (below), HQPlayer following a re-bind of the queue's files,
  the Stop an output switch owes, the resume after a DSP change, a start
  that met someone else's build — waits for the build's end through one
  mechanism (`hqp_link.through`: the watch's event, never a poll, bounded by
  the build's limit, called off when the work goes elsewhere or a newer
  intent supersedes it), checks again whether it is still wanted (the
  queue's generation, the output) and goes on. A build HQPlayer does not
  finish, or goes away during, gives it up with why in the log, the mirror
  marked lost: HQPlayer gets the queue back once it answers again. A
  person's queue edit meanwhile is refused as busy (since 2026-11-22 no
  filler adds an album's tracks as they arrive: every slot is in the queue
  from the tap).
- **Output switch, address change.** A switch away stops HQPlayer if it
  plays or pauses an entry this node gave it — one this attachment handed
  it (a slot removed since from a playlist that is no mirror is still
  ours), or a slot of the queue as it stood at the switch, never as it is
  once the Stop goes; another controller's entry is left playing, a file
  this node handed some HQPlayer once among them. The Stop
  is the link's late Stop, on its own thread, which outlives the backend
  that owed it: its Status is held until HQPlayer answers — through a build
  it is in, or a silence no build of ours explains, up to the build limit,
  nothing else sent meanwhile — and the switch waits for its first outcome
  (the Stop sent, or not needed) a second at most: past it the answer says
  HQPlayer builds or is not answering and will be stopped once it answers,
  and the new output starts. The detach waits for no teardown — that Stop's
  answer, or a person's Stop tearing HQPlayer's output down or still waiting
  its turn on the connection — and not
  for the old poller: a question of its still waiting for the connection is
  not asked, and one HQPlayer has yet to answer is not waited for. A lost mirror owes the Stop too: it
  is no health matter. Picking HQPlayer again supersedes it — the picker
  and an address set back register the attach before anything is released
  — and it is never sent while the benchmark drives HQPlayer, nor by a
  stopping node, nor after a connection that broke. Picking the HQPlayer
  already driven again (any alias) changes nothing in playback — no detach,
  no attach: a DSP change, a resume, its spot go on. Another HQPlayer's
  address retires the old link: what is left of a DSP change, a start, a
  resume, a mirror send is not sent there.
- **The DSP change** (`change_dsp`, behind `/config` and the assistant's
  filter, shaper, matrix profile and convolution tools). Each knob's Set*, then a
  `<Status/>` held on the same connection until HQPlayer answers; the next knob
  goes only then. Past `BUILDING_AFTER_S` the change answers at once with
  what was taken and refused so far, the knobs still to go and the build;
  the rest follows behind the answer, and its outcome rides the player status
  (`dsp_change`) of the attachment it was made in, under an id no restart
  repeats — a knob refused there is toasted in HQPlayer's words, once per
  change and tab, and an output switched away forgets it. A held Status
  HQPlayer did not answer — a build it did not finish, a connection that
  broke — an output lent meanwhile, or a newer intent that supersedes the
  rest (another DSP change, a switch away) ends the change there: the knobs
  after it are reported as not sent. Built, a change made while HQPlayer played
  an entry of ours resumes that queue track at its second only if HQPlayer
  came back stopped (6.2.3 on Windows did; 6.2.4 plays on) — the entry read
  in the change's own command sequence, before its first knob, against the
  queue as it is then (an old queue's entry while a replace still adds is
  none of the queue's), HQPlayer's state read again right before the
  resume, in the same command sequence, after any build begun meanwhile; a
  newer intent or another queue drops the resume, another controller's entry
  gets none, and on a playlist that is no mirror the resume is a start of a
  play press (below), which a newer DSP change still drops.
- **A start is a build.** Play waits for its own answer; a SelectTrack starts
  a stopped HQPlayer by itself (its log: "GoTo 1", then "Play (1/0)"), so a
  slot is resumed as SelectTrack, then Seek (a slot HQPlayer opens by path; a
  streamed one begins at its second with no Seek — "Streams go under the
  stream contract" below) — landing in the start's opening
  run of silent frames, before anything is heard — then Play
  (`HqpBackend._start_at`); a jump to a slot HQPlayer refuses sends no Play.
  A start waits without the queue lock: a replace that plays, and a rebuild
  that plays on, mirror the playlist under it and start once it is let go
  (`PlayerBackend.queue_start`), so a queue edit meanwhile is refused (409)
  or waits as background work, never parked behind the build. A start that
  meets someone else's build there is not refused — the queue was
  committed: it waits for the build's end on the link, behind the answer; one
  a newer intent drops (a Pause first) leaves its slot and second as the
  spot, for the play press — unless a start was taken or a spot set since it
  was owed (the spot's generation). A paused
  HQPlayer whose playlist is rebuilt is left stopped at its spot, never
  played to be paused again: the status names the spot's slot and carries
  `resume`, Now Playing's bar stands at that second of the track's length (a line "Play resumes at
  m:ss" beside the track until 2026-11-14: Now Playing shows the player alone since), the next
  reorder and a "play next" anchor on that slot, and the play press resumes
  it there. The spot names a queue item, not a slot: an insert or a removal
  before it moves its index, an append after it changes nothing, and it goes
  with its item — the status's `resume` carries the item, and the manager
  reads its slot off the queue it reads the status's version from, so an
  edit between the two reads never names another slot or a wrong `at_end`
  (since 2026-12-18, B-470). A renderer names the item its spot is held
  on, else, as the browser does, the one at the slot it stands on — which,
  after an edit, is right once the output has found its slot again, as its
  `queue_index` is. Stopped there, Next and Previous only move it a slot, to
  its start — no command, no sound — and, no start from it under way, a Seek
  moves its second, nothing sent (since 2026-11-01; HQPlayer's own Seek found
  no take of ours to move);
  a tap on a track plays that track. A
  start taken spends it — a plain Play too — spent under the command lock
  the start held, so a start dropped meanwhile puts none back. One
  HQPlayer answered past the build limit, given up on, is judged at
  HQPlayer's first answer since that names a slot (an opening tick names
  none): playing or paused on its track, it was taken after all. And a tick
  that reads HQPlayer playing the spot's very item — its position moving on
  the same take since the tick before, a transit answer's (the entry
  before's, running on) never — spends it, whoever started it (since
  2026-11-01): an advance or a start judged before HQPlayer played it, a
  person's word in its own window. A command refused,
  as busy or by HQPlayer, leaves it. Back on HQPlayer after another output,
  the slot the queue was on is a spot when the attach found HQPlayer
  stopped; one that plays keeps its own place. A start of the node's own
  that HQPlayer stopped on by itself — judged `not_played` or
  `rate_refused`, a refused output rate among the causes — leaves the spot
  at its slot, at the second the start went to (since 2026-10-31): Desktop's
  own stop rests on no entry, and Play then started HQPlayer's first entry.
  Now Playing keeps that track with its diagnosis, Play starts it, Next and
  Previous move from it; HQPlayer playing another entry of ours on a take no
  command of the node's made since — the person's start in HQPlayer's own window —
  spends it (since 2026-11-09, Roon coexistence: Pause then Play restarted
  the refused track), never a takeover's; on HQPlayer 6 the take that plays
  tells who made it, so a filter change of the node's at the spot before the
  person's start spends it all the same, and a Seek, Next or Previous that
  moved the spot (sending nothing) leaves it the rest rule's on either. A
  status HQPlayer was asked for before the rule left the spot spends none
  (since 2026-12-26: the track played before a tap that failed took the
  tap's place). HQPlayer's own advance onto the next entry of ours,
  stopped on the same way, leaves it too, at that slot at 0 (since
  2026-11-01): an album boundary into a rate the output family refuses — a
  44.1 kHz album, then a 96 kHz one — is the commonest road there. An
  advance closed on the refusal its log named can meet, last, the one
  playing status at 0 s of a filter HQPlayer builds before it refuses: no
  play, and the spot is set there all the same (since 2026-11-01) — a
  position moving on spends it, as above. The rest is judged at the reading
  the attempt closed on (since 2026-11-09), never at the tick the status last
  showed: an opening answer gives no verdict, and judged on the stop before
  it the spot stood under what HQPlayer opened, Pause then Play restarting
  the refused track. A reading with no verdict is judged by what its URI
  names — the start's own entry is a rest (the build's playing answer in its
  opening shape), another entry none — and a close on one that says nothing
  yet (no URI from this build, a state the SDK does not name, a stop under
  way) leaves the rest to the next reading that says it: a stop is a rest,
  whatever names its entry, its own entry playing one too, another entry or
  a pause none. Any start watched or closed meanwhile (the node's Play, a
  tap, Next or Previous onto an entry, a new queue, HQPlayer's own advance)
  drops it. Only an
  entry of ours in a mirror in step or a tail mirror (the advance names its
  target only there); not a stop while another controller holds HQPlayer
  (Roon, its own window), and a spot set since stays. Another controller
  that cuts the node's own listen leaves a spot too (since 2026-11-01): the
  first tick that reads its entry, playing or paused, after one that read
  the node's own — named by what its entry is, not by its place alone — the
  take moved once since and the listen not ended by then, sets the spot at
  that slot and the second of the node's last own reading. So does a tick
  whose playlist holds an entry the node never gave HQPlayer, the take moved
  since, whatever HQPlayer plays or refuses of it (since 2026-11-09,
  Roon coexistence: Roon's stream at a rate the output family refuses, its Play
  sent again and again — nothing of it ever plays; before, no spot was
  left); where HQPlayer names no take (HQPlayer 5), only for a listen read
  while the playlist was the queue's mirror. A start of the node's still in
  its watch window when the other controller cuts it is judged on what
  HQPlayer did with it before — it played — never on that controller's
  playlist (since 2026-11-10; before, "HQPlayer refused the file" stood
  beside the takeover's spot). Now Playing keeps that track,
  stopped there, at the spot's second of the track's length (since
  2026-11-11: a stopped HQPlayer gives 0 for both, and the bar read
  00:00 / 00:00) — external while the other controller plays, with no word
  of that controller on Now Playing (since 2026-11-14, a check of
  the toasts: a line "Play resumes at … · another app has HQPlayer" stood
  there from 2026-11-11) — and Play takes HQPlayer back at it; a Seek
  moves it, nothing sent. What the other controller did is told as a toast
  on every open page, wherever the person is (since 2026-11-11, decided at
  a listening check), and the toast stays until its close or
  the node's own Play ("Output events", below). A take-back that
  controller stops before it plays — Roon's own Stop, sent a set time after
  its Pause (5 s, recorded), landing on a start made meanwhile — is that
  controller's stop, not HQPlayer's refusal (since 2026-11-10, Roon
  coexistence): a Stop the node did not send while a start asked
  for under another controller's hold goes — a Play pressed, a new queue
  played — that controller holding HQPlayer paused (its own Stop due) or
  HQPlayer having started it (its audio left: one playing answer at 0 s is
  how a start it refuses may look), with no refusal in HQPlayer's answers, no
  cause in its log nor one the rate check names, and, for a stream, HQPlayer
  having asked for it in time (else it is `no_fetch`), is judged
  `other_stopped` — HQPlayer stopping a take-back from a playing controller
  at once is its own refusal, as before; the node sends
  nothing more, the spot stays at the take-back's second, and its toast
  says "Another app stopped ‹output› — Play resumes at …". Where HQPlayer stopped
  on the other app's track at that verdict, its
  log is read and the refusal it names is said in the node's words — "HQPlayer
  refused the other app's track", "No output rate for 96 kHz in its output
  family. Play takes HQPlayer back at …" — as a toast (since 2026-11-11; from
  2026-11-09 to then a row of its own under Now Playing's meta row)
  whose Why? opens the
  Why sheet with HQPlayer's own line: an attempt of its own (the Diagnostics
  list's "Another app's track"), never one of the node's plays. Each refused
  track of that app's gets its own, and so does one after a takeover whose
  first track played: with the spot standing (a Seek moving it among the
  person's words) and HQPlayer stopped, a playlist that holds an entry the
  node never gave, the take moved since the last read by no command of the
  node's, the log is read again — one read at a time, only what HQPlayer
  logged after its newest add, so a read between the other app's add and
  its Play names nothing and the next take is read; a playlist is read for
  no more once a row names its refusal or a second read finds none (a cause
  the node has no words for: the other app's Play sent again costs two
  reads, not one a second) (since 2026-11-10). A known limit (since
  2026-11-10): after the node takes HQPlayer back from a Roon
  that had stopped itself, Roon keeps its link, and its next Play Now sends no
  Stop — HQPlayer keeps playing the node's track, Roon's stream waiting behind
  it while Roon's screen names its own. The node cannot tell that from Roon's
  gapless append of its next track (a foreign entry behind ours either way)
  and sends nothing: Roon's Play Now waits for Sautium's track — press Stop in
  Sautium first. While Roon keeps that link HQPlayer has one transport for
  both: Roon's Pause pauses Sautium's track and its Play resumes it (a
  listening check, 2026-11-11), the node still sending nothing; and
  at that track's end HQPlayer moves on to Roon's entry behind it by itself —
  a takeover, read off the playlist at that tick, never an advance of the
  node's (below). Next and Previous there — and at any spot while another controller
  holds HQPlayer — start the slot beside it, from its start, as a tap there
  (since 2026-11-09: a press that starts playback takes the
  output back; at either end of the queue the spot stays); Pause and Stop
  while another controller plays through HQPlayer send it nothing, the spot
  standing, and a start that waited for its stream leaves its own. A listen
  ended first by the node's own word — a Stop, a start, a Seek or a clear —
  or by HQPlayer moving on by itself from a track not at its end, was cut by
  no one; a takeover in a start's
  first seconds, its position not yet moved, cuts it all the same, but no
  spot set or moved since the listen's reading (D6's, the person's) is put
  back over. A listen that played out — read in its last seconds, or, where
  HQPlayer names no take, long enough ago to have played them — was cut by no
  one either. One read in its last seconds is a track that counted as played:
  where HQPlayer names the take (HQPlayer 6) and it then moves onto an entry
  the node never gave — read playing or paused, or told by the playlist read
  at the stopped tick that saw the take moved (the entry after ours another
  controller's, or ours, found by what it is, gone from that controller's
  playlist; an entry of no one's elsewhere in the playlist tells nothing) —
  the takeover leaves the spot at the slot after it, at 0, and holds no
  listen (since 2026-11-11, a listening check: Play then started
  the queue from its head); at the queue's last slot none follows — no spot,
  and Play does what it does at the queue's end. A playlist that tells the
  take went on to an entry of the node's, or to none, is HQPlayer's own
  advance or end, and that listen judges nothing later; another controller
  that takes HQPlayer while that advance is still watched leaves the spot at
  the advance's entry, at 0. On HQPlayer 5, which names no take, a listen in
  its last seconds leaves no spot, as before: nothing there tells a takeover
  from a start on an HQPlayer left idle. Where no spot is
  left, another controller took an idle HQPlayer, and while it holds HQPlayer — or its playlist rests there with
  nothing of ours read — a Seek, Next or Previous is refused in words:
  nothing of the queue's to move, and HQPlayer's own would move that
  controller's stream. A start that waited for its stream (below) when
  another controller took HQPlayer is over — that controller's word is newer
  — and its track and second are the spot. While another controller holds
  HQPlayer — as the poller last read it, whatever the status says meanwhile
  (a take-back that waits for its stream says "loading") — or HQPlayer rests
  on its playlist with nothing of ours read (drifted to an entry the node
  never gave: Roon's stream before its Play, since 2026-11-09 — or Roon's
  refused stream under the takeover's spot, Roon's Play sent again; read off
  the poller's own reading too since 2026-11-24 — until then a start that
  waited for its stream there, its status naming the slot it waits on, made
  that playlist read as the node's), an append (the
  radio's, a person's), the radio's own clear and a new queue
  put together without playing it are the queue's alone: nothing goes into
  that controller's playlist; the press that takes HQPlayer back hands the
  queue over, and a new queue that takes it back owns it from its own
  hand-over — the clear ends the hold read before it, so what follows it (the
  radio's batch) goes to HQPlayer. The radio refills nothing from the spot
  a takeover left. A Play there sends nothing — no Stop, no clear, no add —
  until the slot it would start is known to open (since 2026-11-24; before,
  a Play on a node whose queue held eight files of a disk long gone sent
  the Stop, the clear and eight adds that failed: the other node's music
  gone, nothing played). A new queue played whose first slot is a stream
  still to come is the queue's alone, as one put together without playing
  it, and its start waits on that slot in the node — Now Playing "loading"
  it while the other controller plays on; the play press of the queue the
  node holds waits the same way on the first slot from its target on that
  may open (`HqpBackend._press`). The landing hands HQPlayer the queue
  afresh — the takeover, at that moment; a stream that fails is walked
  past, onto the next slot that may open; where none does, HQPlayer was
  sent nothing — a Play is refused in words ("nothing from slot 1 on is on
  this HQPlayer"), and a new queue's rows say each stream failed. A slot
  that is a file of this node is the playback manager's to look at, never
  the output's — before a new queue's start and, since 2026-11-24, before a
  Play or a row's tap on the queue the node holds
  (`PlaybackManager.before_start`): a folder that went with no event is
  recorded there and the slots' ways in read at once, so the press finds a
  stream to wait for, or, where this node streams nothing, the Play is
  refused in words (409 `not_here`) with HQPlayer sent nothing; one
  in that HQPlayer's own library goes at once. Not covered: a file the node
  can read and HQPlayer refuses still answers after the Stop, and so does a
  stream that landed once whose refetch fails. With no other controller a
  streamed album empties the playlist at the tap, as before.
- **The mirror's state** (`HqpBackend._mirror`): in step; a tail mirror;
  lost; drifted. One rule tells the last two apart (since 2026-12-26,
  B-671): what the node itself leaves undone is **lost**, and one hand-over,
  the reconverge, gives it to HQPlayer; **drifted** is only what HQPlayer's
  playlist was read to be, or a step HQPlayer refused in its words, and is
  the person's Play's.
  - **Lost**: the queue took what HQPlayer did not get, and appends, inserts,
    removals and new orders are the queue's alone from then on. Through
    (`_lost_by`):
    - *a silence*: HQPlayer went away, its build ran out, or it did not answer
      a step of an edit, of a hand-over or of a repair — nor said what it
      holds, where the edit had to know. A connection that ended before the
      answer is one (since 2026-12-25): the step may have been carried out,
      and that is no refusal. So is an edit with no entry of HQPlayer's to go
      by: it moved on from the slot the edit was planned on, reads no slot of
      the queue's or a file queued at more than one, or stood stopped as a
      radio began (its clear keeps no entry of the seed) — and a new order
      made while a start waits for its stream, planned around that slot;
    - *a restart*, HQPlayer back empty or on the node's own older entries;
    - *an add it owes the answer to* (since 2026-10-31, below): till then no
      step and no tail mirror either;
    - *a start on its way* ("behind"), which a hand-over would stop or drop:
      the queue was re-bound, or a stream came back in another shape, as
      HQPlayer stood stopped with one — a tap that waits for its stream or
      that HQPlayer builds stopped on no entry, its own advance between two
      tracks, read or not (on HQPlayer 5, which names no take, told by the
      last seconds of an entry with one after it) — or the queue changed, but
      by an append, while HQPlayer took it for a play press — or a radio
      began with a start on its way to an entry HQPlayer did not read yet
      (since 2026-12-26, B-678: its clear would take that entry away, so
      nothing is sent); and so is a queue that moved on over a list that
      stands exactly as the node left it (the attach, below). While HQPlayer
      stands on no entry so, Next and Previous count from that start's slot,
      as from a parked start's;
    - *a refusal* of every file of a mirror, or of a person's replace after
      its Stop: no slot becomes a gap (every slot a gap would read as an empty
      queue held), and the next Play hands the queue over again.

    After any but the last HQPlayer gets the queue by itself, once per loss
    (`_reconverge`). Playing or paused on an entry of ours, what lies behind
    that entry is replaced by remove-after / re-append, the sound never
    stopped; HQPlayer's entry is read again in the repair's own sequence, and
    one that moved on is repaired at its next answer. Stopped, it takes the
    queue afresh. Nothing is sent where its playlist holds an entry the node
    never gave it (since 2026-12-25, B-649): drifted, the next Play takes
    HQPlayer back — whatever lost the mirror, whether HQPlayer plays, and
    whether a hand-over is due or not (`_holds_theirs`, the one place that says
    so for the reconverge and the canary, since 2026-12-26: read as it played,
    or with nothing due, it stayed lost, and the next queue not started was
    sent over the person's list). What lies before a slot of the queue that
    HQPlayer plays or pauses is the past, theirs too: a hand-over due goes
    behind it, a tail mirror. Playing or paused on an entry of the node's the
    queue has no slot of (an older queue's), or on a file queued at more than
    one slot, HQPlayer is sent nothing and the hand-over stays due: asked for
    again once HQPlayer leaves that entry, or the queue changes, never at every
    read (since 2026-12-26; it was asked once); stopped there HQPlayer takes
    the queue, at no spot.

    The hand-over has one owner at a time (since 2026-12-25, B-649, B-528): a
    play press under way; else the words and the start of the queue mutation
    that lost the mirror, or the resume of a DSP change that stopped HQPlayer;
    else, on a stopped HQPlayer, a start on its way; else the reconverge, which
    leaves it to any of them and is asked for at their end. A start is on its
    way (`_start_on_its_way`, since 2026-12-26) until its attempt has closed,
    so that its verdict is the one said, and past that where its window ran out
    with no word of it: HQPlayer may still be making it (a start is watched for
    ten seconds on HQPlayer 5, which names no take, and a minute on 6; the
    hand-over's Stop ended one built for longer), and a stopped HQPlayer needs
    no queue before a Play, which brings it. Then it waits till HQPlayer plays
    or pauses, or a press. The poller asks this of its own reading: a mirror
    that waits costs HQPlayer no question more. A start that waits for the very
    bytes that landed hands the queue over itself. It stays due until the queue
    is handed over or a press takes it on: through another silence, a build
    waited out in vain, a new queue refused whole, a read that names no entry.
    An answer HQPlayer does not give is asked for again at the poller's next
    read, never sooner (since 2026-11-29). HQPlayer refusing the hand-over ends
    it — the next Play —, so does a fault of the node's own (a URI it cannot
    make), and a detach.

    What a person's Play had still to repair is a Play's still when it comes
    again, on the playlist that Play found or what the repair left of it
    (`_Found`, read right behind a Play that takes a pause off, else as last
    judged): however long HQPlayer was away, and cut at any step of the
    repair. Any other playlist was made since: a drifted one, lost amid that
    repair too, is left as it is (since 2026-12-26); one lost to anything else
    gets the queue as the node's own hand-over does, nothing of another's
    taken out.
  - **A tail mirror** when that repair leaves a difference before the entry
    HQPlayer reads: what touches only the tail (an append, a "play next",
    HQPlayer's own advance) goes to HQPlayer as on a mirror, the entry it
    reads naming the slot — a "play next" run piece by piece behind the
    piece before it; what touches the part before it is the queue's alone.
    The entry it reads is its slot's by what it names, whatever way in that
    slot has by now (since 2026-11-24; until then the entry had to be what
    the slot opens, and a slot re-bound under it read as drift). So it is
    after a re-bind, or a change of what opens here (the music folder went,
    or came back: `PlaybackManager.reach_changed`), while HQPlayer plays or
    pauses an entry of the queue's (`_converge_mirror`, since 2026-11-24):
    only what lies behind that entry follows — replaced by remove-after /
    re-append, ending before the first slot whose stream is still to come —
    the entry itself never stopped, restarted or handed again, and what
    lies before it left as the past. Until then a changed entry at or
    before the one it read had a playing HQPlayer rebuilt around its
    position and a paused one taken afresh, stopped: the folder going or
    coming back cut the track that sounded, and with every slot a stream to
    come the node stopped the music and started nothing. The slot HQPlayer
    sounds keeps its way in until HQPlayer leaves it — through a new order's
    rebuild around it too — and is read then (a status that says a start
    under way, HQPlayer between two entries, is no leaving yet). Stopped,
    HQPlayer takes the queue afresh — unless a start is on its way: the mirror
    is lost till that one is over (as the hand-over tells it, above). On an
    HQPlayer another controller holds nothing is sent.
    A start that waits goes at once where its slot opens a file again —
    the folder back, or found by the end of a scan
    (`PlaybackManager.rebind_files`, since 2026-12-25: it waited on for a
    stream nobody fetched any more).
    An edit behind it while HQPlayer reads no slot of the queue's, or a file
    queued at more than one slot it holds, lands on no entry by a guess: it
    is the queue's, the mirror lost. The entry it counts from is placed in
    HQPlayer's playlist by the URI its Status names, the place the Status
    gives only the tie-break between two of the same (`_entry_in`, since
    2026-12-19, B-502): a removal or a new order lists the playlist in its
    own sequence for it — one PlaylistGet more
    each, asked as any request of the sequence is, behind a build the link
    waits out — a play next already did. What the playlist holds behind that
    entry must be the queue behind the slot (since 2026-12-25, B-649): an
    entry put there in HQPlayer's own window has nothing edited by a place —
    the edit is the queue's, the playlist drifted. Before 2026-12-19 the place alone placed it, and a Status that
    still gave the place from before a removal ahead of the entry (the
    answers in transit's shape) put the edit one entry further on. A play next whose anchor HQPlayer
    moved past since the status it came from goes behind what HQPlayer
    reads, on a tail mirror as in step (since 2026-10-24). The slot
    HQPlayer plays or pauses is never removed from it, on a tail mirror as in
    step (since 2026-10-23), and since 2026-12-27 it stays in the queue too
    (QUEUE-NOW-1, the owner's rule for every output: the track that plays, is
    paused or is being started is not taken out; Next skips it). The manager
    judges it first, by the item its latest status names, the track that
    sounds while that slot waits for its stream, or the slot a start that
    still runs goes to (`PlaybackManager._on_deck`,
    `PlayerBackend.live_start`: not one an attempt closed on unplayed, nor
    one a Stop came after, though a radio begun then keeps it still,
    `start_slot`) — the slot, never the track: the
    other slot of a track queued twice goes. Then the removal's own sequence
    reads HQPlayer, which may have moved on by itself since that status: the
    slot it reads there — by what its entry names, never by its place alone
    (since 2026-12-19, B-502: a removal right after the playing track, under
    a Status that gave the place from before a removal ahead of it, was taken
    for that track's, and the one removed stayed in HQPlayer right behind it)
    — or is about to open between two tracks stays as well. Either way nothing
    is removed and the route answers 409, `reason` `playing`; a word held
    meanwhile, a Next, counts from the track that plays. At rest — stopped,
    or not answering — any slot goes, the one it stood on too: what took its
    place is the current one, and Play starts it. Left with it (as of
    2026-12-27): on a playlist that is no mirror (lost, drift) the removal
    asks HQPlayer nothing, so a slot HQPlayer moved on to since the last
    status, a poll ago at most, leaves the queue and plays out; HQPlayer 5,
    which names no take, is read as past a start the moment a tick finds it
    playing at all; and what reads as its own move to the next slot with no
    attempt to judge it — HQPlayer 5's onto a track it refuses, a Stop made in
    HQPlayer's own window in a track's last five seconds — keeps that slot
    until HQPlayer plays or a Stop goes from here.
    A track the queue let go of still plays out where a radio begins while a
    start is on its way to another: the queue keeps the one the start goes to,
    and what HQPlayer still plays under it (since 2026-12-26) the node knows
    for its own — by its take, the track_serial its Status gives there — until
    HQPlayer passes it. It stands before the queue's first slot: behind it
    HQPlayer holds the queue whole, and a removal, a play next (right behind
    it), the canary, the reconverge's repair and Next (HQPlayer's own, onto
    the first slot) count from there. A new order made while it plays out is
    refused: the reorder route asks for a playing slot (409). Left with it (as
    of 2026-10-24): on HQPlayer 5 the radio's clear answered late — or a tick
    read just before it — loses it, reported as another controller's with a
    short skip written; a Next or a Previous held during a play next or a
    removal while it plays out counts from nothing and goes nowhere; and a DSP
    change that leaves HQPlayer stopped meanwhile resumes nothing. The other
    outputs start what they are asked to at once, and let a track go only as
    they move on to it by themselves while its removal is made: a DLNA
    renderer the next it was armed with, taken out too late for the disarm,
    which plays out — it takes back the next it armed after that the moment
    another track follows, and knows any it may still hold (since 2026-12-25,
    B-633 b); a new order is taken there, the track that plays out standing
    where the fewest others change their side of it —, and on this machine and
    in the browser what took the place starts at once, the local engine
    dropping from its buffer what no longer follows and decoding anew from
    there. The status names a track that plays out at no slot and as no other
    controller's, and its listen goes on; stopped on it, the play press goes
    on with what followed it. A mirror
    in step is a tail mirror from then on; a removal whose Status names no
    entry it may go by — or, in step, one not the queue's (since 2026-12-19:
    the place alone had it remove the entry there, another controller's
    playing one among them) — removes nothing, the mirror lost. In step a removal and a new order take no request more
    while the slot the Status's place gives is the one its URI names, or it
    names none (HQPlayer 5), and it counts as many entries as the node handed
    over (since 2026-12-25, B-649: an entry put behind the one playing in
    HQPlayer's own window moved every place after it, the place and the URI
    agreeing still, and a removal here took that entry out); where they
    disagree — that lag, or an edit
    made in HQPlayer's own window no tick has read yet — and on a stopped
    HQPlayer, whose Status counts nothing, they list
    HQPlayer's playlist in the same sequence: still the queue's, the entry
    the URI names there is the one read; another, nothing is edited by a
    place (it would land on another entry, the one playing among them), the
    edit is the queue's, and the playlist listed gets the canary's verdict —
    an edit made elsewhere drifts, never undone behind the entry read by a
    reconverge (`_entry_read`). A play next in step judges the playlist it
    lists the same way before it counts a place from the queue's. An edit
    made in HQPlayer's own window that keeps the number of entries and the
    place of the one playing — two others swapped, one removed and one added
    — is not seen by the count: until the canary's next read (up to 30 s) a
    removal or a new order here goes by the queue's places. A tap goes by them
    too: after an edit there that changes the count, until the next tick
    reads it, and on a stopped HQPlayer, which counts nothing, until the
    canary's read — up to 30 s in which the tap may start the entry put at its
    track's place (left as of 2026-12-25: closing it costs one PlaylistGet
    before the sound at every tap and every Play from a stop). A rebuild, of a playing, a paused or a
    stopped HQPlayer (the last two since 2026-12-25),
    checks the entry it was planned on in the playlist HQPlayer holds, its
    ways in as they were handed (`_Layout.kept`), never in the one it is
    about to hand. The reconverge's repair lists the playlist again with its
    Status: one that changed since its first read has nothing removed
    from it — the entry playing least of all. A radio begun on
    it leaves it in step: the clear keeps the entry HQPlayer reads, and the
    queue that entry's slot — the one HQPlayer moved on to since its last
    status too (since 2026-12-26; till then the mirror was lost there).
  - **Drifted** by an edit made outside this node or a mirror step HQPlayer
    did not take: never reconciled on its own, and never edited by the
    queue's places — a remove, a reorder, a "play next" are the queue's
    alone until the play press re-mirrors. An attach that finds HQPlayer
    **stopped** reads its playlist first (since 2026-12-23, B-605): what the
    node did not put there is another's — somebody's own list from
    HQPlayer's window, another controller's — and nothing is sent, not the
    queue nor what is added to it meanwhile; the mirror drifts as at a
    return, the slot the queue stood on is a spot, Now Playing names it, and
    the person's first Play takes HQPlayer. Until then an attach handed a
    stopped HQPlayer the queue whatever it held. The node's own, taken afresh
    as before (`_left_here`): an empty playlist, or one whose every entry is a
    stream at this node's media proxy (of any session), a file of the queue's
    at an address the node had before (by its token), one the attachments
    before left there in this process (an older queue, another output having
    played since), or a file the restored queue names, in a list that starts
    as the queue starts or ends as it ends — a queue of the whole library
    names every file a person may pick. One foreign entry makes it another's;
    so does an older queue by path after a restart, and a track by path that
    left the queue while HQPlayer played it — those files cannot be told from
    the person's own. It stays another's, whatever the queue takes and
    HQPlayer plays of it, until a Play here, or until it is empty or the queue
    itself. A playlist HQPlayer does not give at the attach leaves the mirror
    lost: nothing goes to it until it is read, and judged as at a return. Begun
    to play from elsewhere by that read, it is lost still (seen 2026-12-26):
    what lies behind the entry read is made the queue's, a person's removal
    among the node's own entries too, an entry of theirs left alone.
    An attach that finds HQPlayer
    playing or paused judges its playlist at once, as the canary does (since
    2026-10-13), before a tap can select into it. So whose a list that is not
    the queue is goes by HQPlayer's state as the attachment first reads it, at
    once or at a later answer, but for that one case (since 2026-12-26, B-672): stopped, one of the
    node's own entries alone gives way to the queue, a person's removal or new
    order in it too; playing or paused, it is the node's own only where it is
    entry by entry what the node left there — lost, what lies behind the entry
    read made the queue's — and any other, a removal and a new order too, is
    the person's till a Play here. What the node left is kept per HQPlayer
    (`HqpLink.listings`), moved by the answers to the node's own edits alone,
    never by a list read: one that differs makes it not known, as a restart of
    the node, a benchmark's run, a radio's clear and more than two edits left
    unanswered do, and a playing HQPlayer's list is then the person's. The
    playlist is judged so, ahead of the canary's turn, at
    the poller's first answer that reads an entry not ours while the
    mirror is in step, or (since 2026-12-25) counts another number of entries
    than the node handed over (once per entry, count and queue version), and the first
    whose take moved (its `track_serial` past the tick before's) with no
    command of the node's sent since that makes HQPlayer take an entry — a
    start, a DSP setting it may rebuild the transport for (since
    2026-11-01): another
    controller's start whose Status names no URI (Roon's raw stream) is no
    longer the layout's slot until the canary. A gapless advance through
    our own playlist is read too, and stays ours: one PlaylistGet — and so,
    since 2026-11-11, is the stopped tick of HQPlayer's own advance from an
    entry of ours (left out as explained until then): the entry it moved
    onto may be one another controller put behind ours (a Roon that keeps its link, above).
  - **The play press** on a playlist that is no mirror: Play on a pause of
    an entry of ours only resumes (the tail behind the entry read is
    repaired as above, what another put there taken out: a person's Play) —
    HQPlayer asked first, once, in the Play's own sequence and waited for as
    the Play is (a build once it is late), whether it still plays or pauses:
    one that has stopped since the last tick takes the queue as from any stop
    (since 2026-12-26, B-664: its own Play went, and it began its list from
    the top, at a track whose file a scan had just found gone);
    Play from a stop, a tap, Next or Previous while it
    plays — and a Play or a tap while another controller holds HQPlayer,
    its entry playing or paused at the last tick, whatever the canary last
    said (since 2026-11-01: never HQPlayer's own Play, nor a resume of that
    entry; since 2026-11-24 only once the slot the press would start is
    known to open, above) — hand HQPlayer
    the queue afresh — once — and start a track, in the background: the
    route answers at once, naming the track it will start (`starts`), and
    the status says "HQPlayer is taking the queue again". The queue lock is
    held only to read the queue and to judge what HQPlayer took, never
    through the hand-over: no route waits for it. Every play intent while it
    runs is a start of its own, numbered as it comes, and at its end the
    newest one no newer intent superseded goes: a Play starts the newest
    target again at the newest start's second (the press's own spot's, or a
    Seek's made meanwhile), a tap its track, Next and Previous count from
    the newest target — those three from 0 s. A Pause or a Stop drops the
    start and the hand-over still completes — HQPlayer stopped at the
    target, the next Play starting there without one — while a start of the
    press is live; one made once none is (a tap that yielded) goes on what
    plays, and the press rebuilds nothing; a press that found
    the playlist the
    queue's again (a reconverge got there first) hands nothing over and
    stops HQPlayer for a Pause or a Stop made meanwhile. A Seek decides
    nothing about playing: it changes the second of the newest word — the
    newest start's (a start of its own, the same target), or after a Pause
    or a Stop only the spot the press leaves. A new queue (a replace) is the
    newest word as it is asked: what the hand-over still had
    to send is dropped, a press it overtook takes no more words — a Play, a
    tap or a DSP change's resume made then is one of its own — and hands
    HQPlayer nothing the reconverge should wait for. One the command lock
    refuses (HQPlayer building, not answering) withdraws its number: it
    supersedes nothing, and a DSP change's resume still goes. While the
    press drives HQPlayer the play gate asks it nothing (a question would
    wait behind its Stop and adds). A queue edit meanwhile is the queue's: an
    append follows behind what HQPlayer took (in step); anything else — a
    radio begun meanwhile too, which keeps the track the press starts (since
    2026-12-26) — loses the mirror, the start going at HQPlayer's own entry
    for the target — one taken out of the queue in the very moment of the tap
    starts the next track still queued (since 2026-12-27 no later removal
    takes it, QUEUE-NOW-1) — and what lies behind it is the queue's once that
    start is over (since 2026-12-26, B-671: a row
    removed right after a tap played all the same, till the next Play). A queue
    that holds nothing for HQPlayer by the time the press hands it over
    (emptied while the press waited its turn, every slot left a gap there)
    is handed as an empty queue is: Stop, then a PlaylistClear of its own,
    no add carrying one — another controller's playlist cleared as any
    press's first add clears it — and nothing starts (since 2026-12-19,
    HQP-DRIFT-1: until then the Stop went alone and the mirror was called
    in step over HQPlayer's old playlist, which the canary then took for an
    edit made elsewhere); a clear it does not take loses the mirror. Next and
    Previous at a stopped spot only move it; at either end of the queue they
    send nothing — and since 2026-12-15 (B-464) neither do they while
    HQPlayer plays or pauses there: its own Next at its last entry is
    refused with no words ("HQPlayer refused Next", Desktop 6.4.2), so the
    node judges the end itself (`PlayerBackend.beside`: the slot after it
    that HQPlayer holds or will hold, a slot it refused passed over), and
    the track plays on — from the entry HQPlayer's status names as the
    word's turn comes where no tick named it yet or its own advance since
    the last tick would change the step (read only there). Where the slot beside is one
    HQPlayer holds no entry for (the horizon's, a landed one not yet
    handed, one whose bytes are away), Next is a tap on its row; a horizon
    whose stream failed is passed over. Where the queue ends rides on every
    status (`at_end`). Whether a paused HQPlayer plays at its own Next, or
    moves on and stays paused, and what its Status says meanwhile, is not
    known (from a playing one it was measured, from a paused one it was not,
    as of 2026-12-26). So a Play, or a tap on that row, right behind the Next
    is taken for the start the Next began and kept with it (`Attempt.play`,
    B-678; until then it was taken and dropped, and an HQPlayer that stayed
    paused stayed silent): where a status says HQPlayer is paused, it goes, a
    start of that track — not on another controller's playlist, nor once a
    newer word superseded it (since 2026-12-27) — so a pause made in
    HQPlayer's own window before any status says it plays is undone: nothing
    tells the two apart; where HQPlayer plays, or stands stopped between the
    two tracks — they differ in rate, and it builds — nothing more is sent. A
    status within a second of the Next that says paused on the take from
    before it is no answer yet (`UNSAID_S`).
- **The start on its way is where the queue counts from** (since
  2026-12-26, B-678). While a start the person asked for is not read playing
  yet, Status may still name the track before it: a tap's or a play press's,
  one that waits for its stream, one HQPlayer builds — past its window too —
  a Next's, HQPlayer's own advance between two tracks
  (`PlayerBackend.start_slot`). A "play next" goes behind that start's
  track, and a radio keeps it as its seed: a radio is a queue edit as any
  other and supersedes no start — only a new queue does
  (`CanonicalQueue.replaced_since`; the assistant's queue, an album's Play,
  a session played again). While HQPlayer still holds the list the queue has
  left by such an edit, Next and Previous press the slot beside that track:
  HQPlayer's own would move it in the old list. A start whose track the queue
  dropped meanwhile takes no Play there (since 2026-12-27): HQPlayer is
  handed the queue. Until 2026-12-26 the radio was a
  new queue: begun right after a tap, it dropped the start or cleared its
  entry, and stood complete and stopped at its first row till a Play; and a
  "play next" went behind the track before, to be passed over. On HQPlayer 6 a status that names the
  take a jump left is none of the new start's (`Attempt._of_its_own`);
  HQPlayer 5 names no take, and there it still counts as one.
- **Words during a queue mutation** (since 2026-10-13). A replace, a new
  order, a re-bind's or the reconverge's rebuild, the radio's clear — and,
  since 2026-10-14, a "play next" and a removal, which move HQPlayer's
  entries under a slot — hand HQPlayer a playlist under the queue lock, and
  commit the queue only after it: the person's play intents made meanwhile
  are held as a play press holds them (`PlayerBackend.mutation`,
  `HqpBackend._hold_words`, which numbers the mutation in the same step:
  every word held is newer than it), answered at once (`starts`, the play
  gate asking nothing), and the newest one no newer intent superseded is
  carried out once the queue lock is let go (`queue_start`) — on the queue
  as it then stands, the mutation committed or not (since 2026-10-14), as
  the same word would go then: a start at its slot's entry while the mirror
  is in step, else as a play press of its track (HQPlayer's entries are no
  slots of a tail mirror's or a lost one's). A held Next or Previous counts
  the slot beside as one with nothing in flight does (`beside`: a slot
  HQPlayer refused passed over, one it holds no entry for counted), and a
  start on a slot HQPlayer is not handed — a stream still on its way, or
  one that landed meanwhile — goes as a tap on its row: it waits on the
  stream, or hands HQPlayer the queue from there (since 2026-12-18, B-469;
  the step counted HQPlayer's entries alone, and a Next onto such a slot
  was answered as a start that never went). A word names a track, never a
  slot, translated against what HQPlayer is handed — the queue sheet still
  shows the old queue while a new one loads, so a tap carries the track it
  showed (`/jump`'s `track_id`) and plays it wherever the new queue holds
  it, from its start; a track the mutation takes away is refused in words,
  and the words before stand. The same holds with nothing in flight, on
  every output: a sheet not refreshed yet after a queue played from
  elsewhere taps the track it showed, wherever the queue holds it now
  (`CanonicalQueue.slot_of`), and one the queue no longer holds is refused
  in words. HQPlayer decides the tap as its start goes, under the command
  lock (since 2026-10-14): a mutation begun between the tap and its start
  holds it, one committed meanwhile moved its track's slot (found by its
  track, as the first check finds it), and a playlist that is no mirror by
  then makes it a play press — whatever it becomes numbered as the tap was
  asked: its number holds only once it goes, so a tap refused there
  supersedes nothing and a word made after it stays newer. A word made while
  it waited its turn was taken on what played, without it, and stands: the
  tap yields to it — a held tap is not carried out, and a play press it
  became, holding no Pause or Stop, rebuilds nothing, never leaving HQPlayer
  stopped (since 2026-10-14). Not to a Next or a Previous at a stopped spot
  made with nothing in flight: it moves the spot without the command lock
  and takes no number, and the tap still plays (left as of 2026-10-24:
  whether such a step is numbered, the tap yielding to it, is the owner's
  call). A start so
  superseded takes no more words (since 2026-10-23): the words held after
  it count from what played, and the press, holding no Pause or Stop,
  takes none but a start of its own — a Pause, a Stop or a Seek made
  while it prepares goes on what plays; a
  tap, Next, Previous or a Play from a stop is a start, handed over as a
  press does. A tap whose turn comes after a newer word was held — a
  Seek or a step that moved the spot a mutation leaves among them — or
  went on what plays is held as nothing. An output that holds
  no words (a renderer, the browser) is handed that slot even while a
  mutation is in flight
  (`PlayerBackend.holds_words`). A Play asks again for the start the
  mutation owes — the replace's first track, the rebuild's track at its
  second — and that start goes, numbered as the Play: a Play during a new
  order's rebuild resumes the track that played, at its second, never
  HQPlayer's entry 1. Next and Previous count from the newest start (the one
  owed before any) — with no start made and HQPlayer at a spot (a rebuild
  that does not resume leaves it at one, or it stands at one) they only move
  the spot, as with nothing in flight; with nothing to count from — no
  start, no spot, the queue handed afresh to an HQPlayer that played none of
  it — they move nothing (since 2026-10-14); a held Next or Previous that finds
  a slot among what HQPlayer is handed counts on the queue as it stands from
  where it began — the layout HQPlayer was handed once the mutation changed
  the queue, the queue it left when it did not (a "play next" HQPlayer
  refused whole, a removal it refused), a Play or a Seek after it keeping
  the count — and it begins at the track HQPlayer plays as the edit's own
  read finds it (a "play next" placed behind a track HQPlayer moved on to);
  one that finds no slot there moves nothing, even where the queue left has
  one. A Seek changes the newest word's second — after a Pause or a Stop,
  the second the next Play starts at, with no word of its own; a Pause or a
  Stop drops the starts before it and always goes — sent, unless the
  mutation's own Stop stopped HQPlayer: then nothing starts and the spot is
  left at the newest start's track — and a DSP change made while it is held
  resumes nothing over it (since 2026-10-14). With no track to count from —
  HQPlayer plays on, or the reconverge knows no slot it stood on — a Play or
  a Seek acts once the queue stands, as it would then (a Seek before a Pause
  still holds when a Play follows). Each word goes under the number it was
  held with, never numbered again — a word the person made after it, waiting
  its turn, is never undone by it — and its outcome is its own, never the
  mutation's route's: overtaken by a person's newer word it does not go, one
  that meets a build goes once it is done, one HQPlayer refuses is logged. A
  start whose track the queue it lands on does not hold — a tap on a new
  queue that did not commit — is said with that queue's refusal; a new queue
  HQPlayer refused whole is answered as one (`QueueRefused`, in HQPlayer's
  words). A play press asked while a mutation holds words is one of them,
  and the reconverge yields to a press asked before it, and to a mutation's
  words until they are carried out (since 2026-12-25; the mirror's state,
  above).
- **Gaps** (since 2026-10-13). HQPlayer's playlist is the queue without its
  gaps, in the same order: a gap is a slot this HQPlayer does not hold —
  nothing it can open (a slot whose stream failed — before 2026-11-22 also
  a file held only in another HQPlayer's library and one that left the
  library, which stream there since: the slot's way in, `QueueItem.play`, is
  read again at every mirroring, so a copy that came back is handed over),
  or a file it
  refused while it took the rest of the batch (until the next full mirror
  hands it over again, or the slot is re-bound to another copy — kept by
  the HQPlayer's link, so a backend attached to it again sees the same
  gaps). A gap stays in the queue, named in `/api/player/playlist` (`gap`),
  and is never handed to HQPlayer: the queue sheet fades the row and names
  why on a line of its own; a tap on it is refused, the jump route
  answering the output's words (`refusal`), which the sheet shows; a start
  at a spot on it goes from the next slot HQPlayer holds at 0 s, Next or
  Previous at a stopped spot skip it, and a "play next" anchored on it goes
  after the last entry HQPlayer holds before it (a new order made while
  stopped there is a rebuild). A gap is never the entry HQPlayer reads,
  though the same track may be queued at a slot it holds. A "play next"
  whose place HQPlayer's playlist cannot give (shorter than the queue it
  holds) is the queue's alone, the playlist marked drifted — never added at
  its end. A queue slot and HQPlayer's entry are told apart by type
  (`hqp_backend.Entry`), the layout (`_Layout`) is the one translation
  between them, and SelectTrack and PlaylistRemove take only an entry. The
  clear of a full mirror rides on the first add HQPlayer takes.
- **A hand-over stands on one run of HQPlayer** (since 2026-12-25, B-649).
  Its tracks go one PlaylistAdd each; once HQPlayer ended a connection since
  it took the first (`HQPlayerClient.losses`), its playlist is read — one
  request, only then: still holding what it took, the rest follows behind;
  without it, HQPlayer restarted, and the hand-over ends as one it answered
  nothing of — the mirror lost, the queue handed back at its next answer, a
  new queue refused as before its first track, no start by a place — a
  rebuild leaves its place to the next Play, and so does a start sent once
  the last track was taken, before the restart was read or after it. So does
  the second part of a play press's, the tracks added while it went. A
  restart whose rest HQPlayer refuses, none taken to look for, is read at the
  poller's first answer, at an attach too. Before,
  the rest landed in the empty playlist and the mirror was called in
  step: the first tracks missing, the start on the second.
- **What HQPlayer refuses whole** — every file it was handed (the disk or
  the proxy out of its reach, or the files themselves) — commits nothing of
  a person's replace or append and keeps a mirror's queue whole, none of it
  a gap: the mirror is lost and the next Play hands it over again; a replace
  none of whose files this HQPlayer could open is refused before anything
  is sent. One notice per batch names what was refused and both causes it
  may have; a batch it takes whole ends the last one.
- **The assistants' transport** (both surfaces: `tools/definitions.py` and
  the MCP server) goes through the backend's own routes (`/api/player/*`,
  whose answer carries HQPlayer's refusal for the assistant to quote): the
  link the watch hears, the play press's spot, the playback trace — and a
  play command waits as long as its start may build. Their questions go
  through the link too: the in-process assistant's on it directly, the MCP
  server's (a process of its own) through the backend's routes
  (`/api/hqplayer/state`, `/api/player/status`), so it keeps no connection
  to HQPlayer at all. A list HQPlayer did not give comes with its refusal
  (`refused`), and a name is picked exactly as written before any case of
  it or any part. A filter, modulator or matrix profile set by name is a
  command from its first step: the list it names from is read behind the
  command gate, refused at once in the link's words while HQPlayer refuses
  people (since 2026-10-13 — read as a question, it waited into the
  silence and answered with another line).
- **History rotates once the output took the queue.** A play route's
  session rotation runs inside the replace (`PlaybackManager.replace_queue`,
  `archive`): once HQPlayer has taken the mirror, under the queue lock,
  before the commit — a play refused at the gate as busy, at the mirror or
  by HQPlayer itself leaves the listening history as it was; one whose
  HQPlayer is offline commits with no mirror and rotates it as any replace
  (since 2026-12-19, B-485). The rotation reads
  the old queue there and hands its write to the one writer of what a tick
  ends (`sessions.rotate_session`, `tracker.hand_over`): the play never waits
  on the database for it, and a write that fails is an error line of its
  own, never a refused play (since 2026-12-06, B-283). The radio start
  rotates under HQPlayer's command hold, before its PlaylistClear: busy or
  lent, refused before either; a clear HQPlayer refuses leaves the queue as
  it is and the radio follows it, history rotated (one it leaves unanswered
  is the queue's: the radio goes on, the mirror lost). With a start on its way
  the clear is the queue's alone, and the history is rotated all the same.
- **Embedded answers through its builds**, saying it plays with nothing out
  yet (`hqp_benchmark._building`, 25–70 s on a Pi 5): the poller reports that
  as a build too, and refuses nothing — there is no silence to queue into.
  On Desktop the same shape is only a start's opening ticks.

### Ports
Checked with netstat on the Desktop 6 host (2026-10-02):

| Port | What |
|---|---|
| TCP 4321 | the control protocol |
| UDP 4321 | discovery (`<discover/>`) |
| TCP 4322 | the meter stream (below) — the control port + 1, HQPlayer's default (its `HQPLAYER_METERPORT` and `HQPLAYER_CTRLPORT` environment variables move them; Sautium follows the SDK's + 1); HQPlayer logs "Meter connection from …", "Metering started from …", "Metering ended from …" |
| TCP 8019, UDP 1900 | the UPnP renderer and its SSDP |
| TCP 8088 | Embedded: the web interface. Desktop 6 listens too but answers `404 Error` to `/` and `/log` |
| TCP 4323 | nothing listens |

### The meter stream (TCP 4322)
From the SDK's `clMeterInterface`, measured on Desktop 6.2.3 against the FLAC
being played (2026-10-07):

- The client connects and sends nothing; HQPlayer streams frames. While it is
  paused they carry silence (−386 dB); while it is stopped none come — the
  connection stays open and quiet. Two clients can read at once.
- A frame is a 32-byte header `<IIIiffff` (version 1, channels, xformLength =
  1025, xformBits = the source's bits, bandwidth = the source's Nyquist,
  xformTime = 1024 / source rate, xformGain = 2, reserved), then per channel
  `peakMax, peak, rms, rmsMax` (float32, dB) followed by two xformLength
  float32 blocks: the Re and Im of the block's spectrum, which the official
  client draws its spectrogram from. Stereo: 16 464 bytes.
- Frames are cut at the SOURCE rate (a hop of 1024 samples, 43 a second at
  44.1 kHz) and sent in bursts every 160 ms; the levels change once per
  burst. A reading covers ~160 ms, 6.25 a second, and arrives ~20 ms after
  HQPlayer's reported position passes it — `output_delay` (1.05 s there) is
  already accounted for. ~0.7 MB/s at 44.1 kHz, proportional to the source
  rate.
- The levels are measured after adaptive gain, volume AND the limiter, before
  upsampling. Below 0 dB they are exact: RMS read −12.679 dB against the file
  at an expected −12.690 (gain −9.68 + volume −3.01), and `peak` is a TRUE
  peak — it matched a 4×-oversampled peak of the file within 0.023 dB (MAD),
  the sample peak only within 0.18. Past 0 dB they say nothing of the over:
  with adaptive gain off and the volume at 0 dB a master with +2.5 dBTP read
  +0.00 while `limited` climbed 5, 6, 7, 8, 10. `rms` is 10·log10 of the mean
  square (a sine reads −3.01 dB); `peakMax`/`rmsMax` hold since the
  connection opened.
- The spectra are the SOURCE itself, before gain, volume and limiter: each the
  2048-point FFT of a periodic-Hann-windowed block, scaled 2/N, Im negated,
  blocks a hop (1024) apart. An inverse FFT and an overlap-add (the window
  halves sum to one) gave the FLAC back within 2·10⁻⁸ — float32's precision —
  and its true peak to the thousandth.

### The peak meter (HQPlayer screen)
A gain-staging tool (decided 2026-10-07: "not a toy, a tool for setting
gain"), so it lives by the volume control, not on Now Playing: the Meter chip
on the Volume row opens a sheet with an analog true-peak needle per channel
and its own ±1 dB, a step and its effect side by side.

The needle reads what HQPlayer's own levels cannot past 0 dB: the node
rebuilds the source from the stream's spectra, takes its true peak (4×
oversampled) and adds the volume and the track's adaptive gain from the
status poller — the peak before the limiter. Where nothing is limited it
matches HQPlayer's own peak burst for burst (median −0.005 dB, MAD 0.013 dB);
above 0 dBTP it is the over the limiter takes away. A gain stage outside
that sum (convolution, an EQ) is not in the reading. A reading covers 0.16 s
of the source rebuilt — HQPlayer's own burst, however TCP cuts it on the
way — and carries the gain it was made with. While HQPlayer names no track
(stopped) no reading is made: the gain of what plays next is not known, and
the needles rest.

The scale is a classic VU's geometry — deflection proportional to amplitude,
−20…+3 dBTP, a third of the arc on −3…+3 — and the needle rises at once and
falls 20 dB in 1.5 s. OVER lights while it is above 0 dBTP; Max holds the
highest peak since the sheet opened (Reset, or a change of the gain each
reading carries — a volume step, another track's adaptive gain — clears it);
Limited is `limited`, counted from the last volume step. In SDM mode an amber
arc marks −3…0 dBTP: the manual asks for 3 dB of room for the modulator
(§2.15). Since 2026-10-22 the arc follows the atlas's near-full-scale table
where the published atlas — the shipped file, its SDM release dated, on the
engine it shows this HQPlayer's modulators from — holds cells for the
modulator and the rate playing (`hqp_atlas.near_full_scale`, the status's
`sdm_room`): the arc stays, with "−3 dB or lower recommended for
<modulator> at <rate>" once Max enters it, where the table has the modulator
not stable to full scale at HQPlayer's volume 0 dB and stable at −3 dB, and
goes where it is stable to full scale at 0 dB. A cell is stable to full
scale at its volume when every reading it holds is that volume (a reading is
the file's level plus HQPlayer's volume). Anywhere else — that volume not
tested, another major's engine, no shipped file — the arc marks the
manual's advice, as before; an SDM tick that names no modulator or rate
keeps the last word, and a PCM tick ends it. The design reference is
`docs/design/reference/hqp-meter/`.

The socket to 4322 exists only while some page shows the sheet, or a play
attempt's start window wants it (§ "Diagnostics": the start on the meter
stream; such a socket rebuilds no source) (`playback.hqp_meter`). A page states its wish with `PUT /api/hqplayer/meter
{tab, on, seq}` for the `/api/events?tab=` stream it holds; the readings ride
that stream as `meter` messages, and the wish dies with the stream. A
reconnect of the same page takes the wish over, and every connection opens
with `hello`, the page's cue to re-state it. One thread owns the socket and
connects on edges only — an attach, a page's wish, the status poller finding
HQPlayer again, one retry when a flowing stream drops — and reports a port
that refuses or stays silent instead of retrying it. A page that turns the
meter off and on again while it connects gets it: the stop ends that
connect and the newest wish connects again, and a stop's wake-up the newest
wish undid is spent as the session opens, never read as the stream's end
(since 2026-10-13). While the socket is open
no DSP sample is written (`hqp_load`): metering costs HQPlayer work — so
a comparison's speed play (since 2026-12-08, AB-3) closes the sitting's
tap for its reading and opens it again after.

### Comparing by ear (since 2026-11-17)

`playback/hqp_ab.py` (the engine) and `playback/hqp_ab_search.py` (who is
compared, in what order, when it stops), behind `/api/hqplayer/ab*` and a
sheet over the HQPlayer screen ("Compare by ear"): the minimal version of
the owner's design.

- **Two forms.** *Find my filter*: the person's filter (the slot the track's source
  runs) against one candidate a step — blind since 2026-12-10 (AB-5): the
  two play as A and B in an order drawn per step, A / No difference / B —
  the same two played once more after an answer for the one to beat, as a
  focus check, six steps a sitting; candidates are probed contrast first on three axes the atlas
  measures (the phase type, the −3 dB point over Nyquist, the ringing in
  source samples), a bracket per axis narrowed by the answers; it waits
  for the atlas. Since 2026-12-09 (AB-4) an earlier sitting's answers only
  order the next one — an axis heard as no difference goes last, never
  closed; a filter picked as better in any build is heard first — and show
  as the history's lines with "Start again", one tap that sets them aside
  from that sitting on (the rows stay; the sheet says it was done). *Two filters,
  blind*: their filter against one they choose from what this computer keeps
  up with, "A / B" (since AB-5; "1 / 2" before) in blocks of two rounds (each side first once a block),
  stopped by two "no difference", a clear pick (a flat Beta prior,
  P > 95 %) or ten rounds. Filters only, in PCM and in SDM mode; never PCM
  against DSD; never a pair at two output rates. A list with no filter to
  compare says why, by the reason that left out the most (since 2026-11-22):
  none speed-tested on this computer for that mode and engine ("run
  the Benchmark, then compare", the Benchmark's row as the way, where no
  speed play can read one), every other one too slow here, and so on; the
  answers never empty it since AB-4 (2026-12-09). A filter that stopped
  HQPlayer here within a minute (`slow_start`) is left out as that.
- **Since 2026-12-09 (AB-4).** *No filter dropped on a guess*: one with no
  mark of this build at the track's key is a candidate whatever an earlier
  build or the twin key says, read by the warm-up's speed play before it
  plays; only a refusal, the rate arithmetic, a missing atlas reading or a
  start too heavy leaves one out unheard, and each left out by its speed
  has "Try it" (the same speed play). A start too heavy at a prior's key
  (an earlier build's, the twin's) keeps it out of what the sitting plays
  on its own, said at that key and build, with "Try it"; one at this build
  and key has none. Kept up, a tried filter meets each list's own rules (the
  rate, an output identical to his or to a candidate's); left out by its
  play, or refused by HQPlayer, it is said and stays listed. Find my filter
  refused at the open says why from the sitting's view, its left-out list
  with "Try it" beside it, and opens once a try gives it a candidate. Where no play can read it (a
  multichannel track too short to be read on itself — since AB-5 a longer
  one is — a fixed volume, a conversion across families), a
  prior measured as a mark is — a benchmark point or three listens — that
  keeps up admits, and one that does not is said at its key ("Too slow
  here: 1.20×, read at 48 kHz → 705.6 kHz on 6.3.2"). *One verdict*: a key that dropped out is class "no" in
  the picker as in the sheet ("drops out"); a filter the picker shows green
  is never left out as slow. *The chain's end*: however the sitting ends, a
  halt, a failure or a crash included, it leaves him on his own (since AB-5
  nothing is written to HQPlayer's slot before his tap at the result; AB-4
  asked back a filter replaced on "No difference" alone) — and with every axis closed and filters unheard "Keep listening"
  opens them again for the sitting. *Stopped at Auto*: the sheet offers the
  queue's track played or an output rate from HQPlayer's list, set for the
  sitting and put back at its end (`set_rate`, `before_rate`, written before
  the SetRate is sent); refused twice alike, Auto is left to the person and
  the notice says so (`refused_rate`), as a filter or a volume is. Play on the
  first screen plays his filter alone in either form (the owner,
  2026-12-09); the pair's Start waits for a second.
- **The fragment** is a FLAC cut of the track's own file — the passage the
  person chose on the sheet, 20 ms fades, after a lead that carries a mark
  (since 2026-11-23: the 24-bit pattern 0, +4, 0, −4, a tone at
  −126 dBFS under every DAC's own noise; the cut is 24-bit whatever the
  source; `transcode.flac_fragment_path_for_file`) — handed to HQPlayer
  through the media proxy. Owned PCM files here only: a track at the HQPlayer's own
  library, a stream or a DSD file is refused in words.
- **The start is a resume.** The lab run of 2026-11-17 on the development
  machine's HQPlayer, a laptop with a mobile GPU (engine 6.3.3, through the
  capture stand) found Play's own start unstable — Play to the sound at the output moved by up to 0.94 s in PCM
  (once 3.77 s) and 1.4 s in SDM, its median with the filter — and a resume
  from a pause stable (69 ms of spread in PCM, 154 ms in SDM). So each
  fragment of the blind pair is played into its lead, paused at once
  (nothing is heard), and resumed so its sound leaves the output its
  round's silence after the sound before it, or after the person's tap.
  **The chain is not aligned** (since 2026-12-08, the owner's word): each
  of its fragments — its warm-up's and replays' too — is played as soon as
  HQPlayer can once the sound before it is out, from a cut with no lead
  (the 20 ms fade-in kept) and no pause, so its silence is its own need
  (the filter set and the cut added, the build, Play's start, HQPlayer's
  zeros before the source, the output delay), measured from the tap or the
  sound before it out and kept on the duel, never a slip. A pause resumed
  at once would need the lead back (it holds only in a lead), which costs
  more than the zeros it skips. A switch of form cuts the passage again and
  reads every timing anew. A real silence over 5 s says "Long pauses make
  small differences harder to hear". What follows of the lead, the pause,
  P and the check is the pair's.
- **The pause holds at the lead's start** (since 2026-11-24, a finding of
  the benchmark's runs): the Pause goes out at Play's answer, not at the meter's
  first frame, and HQPlayer 6.3.3 carries it out before the source reaches
  its meter — 32 of 32 pauses sent so in PCM and SDM on the same HQPlayer
  (2026-11-23; the 32 sent at the first frame on an idle host held there
  too), its answer up to 4.2 s late when a build held the port, so the
  sitting waits for that answer as long as for a build.
  That is HQPlayer's measured behaviour, not a promise, so the lead's mark
  checks it: the meter's frames are the source's spectra, HQPlayer's own
  frames before the source and through a pause exactly zero — a marked
  frame before the pause's zeros is a pause that took hold inside the lead,
  a slip; a HQPlayer on which it never holds ends the sitting in words.
  The meter's reader is out of the pause: under load it once read the
  position up to 0.18 s short when the pause followed its first frame.
  HQPlayer's Status position is no substitute: on 6.3.3 it moves in 0.04 s
  steps and read 0.0 at every pause of the lab run. The resume waits for
  the meter's first frame (the build's end). The onset and the end are a
  frame's own time in its read (since 2026-12-28 the onset of a play begun
  with no lead is read off its first 0.5 s of frames: below) plus Status's
  `output_delay` for the filter — to σ 12–23 ms in PCM, ~0.1 s in SDM, the spread between plays
  and never the distance from the truth (see below: `output_delay` is a
  reckoned figure); a read the reader came to
  late reads late (a check long: since AB-3 a pair round uncounted), and
  each slip in the record
  (`hqp_ab_slips`) says what read it.
- **Status's `output_delay` can be short** (AB-3's lab evening of
  2026-12-08, HQPlayer 6.3.1, engine 6.4.2, through the capture stand): in
  SDM (DSD256, ASDM7ECv3) sinc-L's was 8.43 s and the capture's about
  11.3 s, so the chain's shown silences around it were off by about 3 s
  (−2.6 s before it, +3.2 s after, four of each). Every other filter in
  SDM and every filter in PCM 16x read within 0.3 s; the meter's run of
  zero frames is no second source (it does not track the delay). Only
  sinc-L in SDM was seen; whether the long sinc family is short there too,
  and whether Status's figure converges through a play, is open (B-319).
  On the development machine SDM sinc-L's start (12.6 s) leaves it out of
  a sitting anyway.
- **`output_delay` is reckoned, not measured** (2026-12-26, AB-BAR-1, the
  records of AB-1's and AB-3's lab evenings read again): on HQPlayer's null
  output it names the same figure to the microsecond as through a network
  adapter, 1.000 s and the filter's own (1.001315 s, 3.229092 s). Against
  the capture's own clock (PCM 16x, engines 6.3.3 and 6.4.2, a network
  adapter into a loopback device) the sound left about 0.4 s after the
  moment the sitting reckons for a resumed fragment and, until 2026-12-28,
  about 0.1 s after it for one begun with no lead, whose first frame
  reaches the meter about 0.3 s late (HQPlayer fills its buffers at a
  Play). What another way to the DAC adds or takes is not measured. An error that is the way's own is the same for every
  filter, so it falls out of the silence between two fragments; it moves
  the sheet's bar, and the first silence after a tap. No fragment is cut
  by it: a fragment's end is the meter's quiet and Status stopped, never a
  reckoned moment (in those captures at least 1.3 s after the sound was
  out on 6.4.2; on 6.3.3, for a short filter, 0.04–0.09 s).
- **At a play's start Status may say another filter's `output_delay`**
  (2026-12-28, AB-DELAY-1, the lab's Status series read again). A filter
  changed over a running stream (engine 6.2.4, 7 of 7 changes): the
  answers name the new filter and its rate at once and give the delay of
  the filter before beside them for up to 0.76 s; `track_serial` does not
  move. After a Stop and a Play (6.2.4, and ~170 plays of 6.3.3): a delay of 0
  first, beside the old name and then the new one, for up to 1.7 s of a
  long build, then the filter's own, there by the first sound on the meter
  in each of 50 plays begun with no lead. So the delay comes last, and no
  field of an answer (name, rate, serial) says it has come. On engine
  6.5.0 (Linux arm64, ALSA; 2026-12-27) the bar of a filter whose own
  delay is ~1.0 s ran 3.0 s behind its sound in every play, beside 0.7 s
  for the other filter's: a delay near 3.27 s taken
  once, at its warm-up. No Status series of 6.5.0 with a change of filter
  exists, so that it keeps the old delay after a Stop too is an inference.
- **A play's delay is what Status says last of it** (since 2026-12-28,
  AB-DELAY-1; until then the first answer after the first frame stood for
  the whole sitting, a 0 too). Status is asked at the meter's reads, 0.1 s
  after its last answer at least, until the play's sound has left the
  output, then each second; an answer counts that names the filter set,
  gives a delay over 0 and is not of a stopped HQPlayer, and the last one
  stands, its output rate with it. A play heard is said by the sitting's
  figure at the meter's word, before Status is asked, so a slow answer makes
  no bar late. Where its last word differs, the filter's `d`, `r`, `tail`
  and rate are corrected for every play after. A figure of a warm-up alone
  is corrected inside the filter's first play heard too: the bar's moment is
  said again for the same `play` (from 0.02 s of difference, what a bar can
  show) and the page follows it, never back. Once a whole play heard has
  confirmed or corrected the figure (`Timing.heard`), its bar moves in no
  later play: a delay of the filter before given at every start would tell
  a long filter from a short one by the jump. The pair's
  check of a silence is made at the play's end, with the play's own delay:
  a round that ran by a wrong one is a slip and does not count. The passage
  learned, with no figure yet, says nothing sounding until its first
  answer. A warm-up with no such answer is played again, three times in
  all, the last time the whole passage and not its 1 s cut; then a
  candidate leaves with the timing's reason ("late"), and
  without their own filter's the sitting ends in the words an HQPlayer 5
  gets. `gap_first_s`, `gap_second_s` and `silence_s` of rows written
  before may be off by the error of a delay; nothing reads them back into
  a decision (the backup's merge copies them).
- **A play begun with no lead is timed by its frames' pace** (since
  2026-12-28, AB-DELAY-1): its onset is the earliest its first 0.5 s of
  frames agree on, each its own time less its place after the first, for
  its first frame is 0.27–0.39 s late (each of 92 such plays, PCM and SDM,
  6.3.3 and 6.4.2). Against the captures (a network adapter) the reckoned
  moment is then early by 0.42–0.46 s for a Play as it is for a resume
  (0.40–0.54 s), where it was 0.06–0.14; and the chain's silence, said
  0.27 s too long in PCM and 0.47 s in SDM, is 0.05 s short and 0.11 s long of
  the captured (medians). A resume's onset stays its first frame's own time: the lead
  plays that stretch out before the music (0.02–0.06 s of difference).
  What is left is the way from HQPlayer's output to the DAC, another on
  each output and unmeasured on ALSA.
- **The sheet's bar** (since 2026-12-26, AB-BAR-1): each fragment heard has
  a number and the moment its sound leaves the output on the sitting's
  clock (`sounding`: `play`, `at_s`, `length_s`), said when its first
  sound shows on the meter (and again where its delay is corrected), in
  the hold's progress on the status stream
  and in the view, each with that clock's time as it is made (`clock_s`).
  The page bounds the distance between the two clocks by when each reading
  was asked for and came, so the bar needs no answer to start, a slow link
  does not move it, and a sheet opened in the middle of a fragment stands
  where the sound is.
- **The warm-up** — at the bottom of HQPlayer's volume range, read back,
  after Start since 2026-12-10 (AB-5; before the sheet until then) — plays every filter the sitting may play once and
  measures its delay, its start, its resume's way to the output and how
  long after its sound its end shows (HQPlayer
  sends all-zero frames through its output delay after an entry's end, and
  sinc-M's ran 2 s longer in PCM). The pair's silence is per round (since
  2026-11-23): what plays between two taps waits for its own slowest end,
  start and resume plus 0.5 s; in the chain (unaligned since 2026-12-08)
  a slow filter lengthens only the silence before it. A
  candidate whose start — Play to its first frame, the build in it — is
  over 10 s is left out ("Takes too long to start here to compare it");
  the person's own filter is excepted, measured again after another
  filter when its first start was (the first play may pay a build across
  rate families), and the pair's sheet says its pauses are long (never the
  chain's since AB-5: there it would label the side heard after the long
  pause). A candidate
  whose silence beside the person's filter, read from the warm-up, is over
  10 s is left out too, in either form (since 2026-12-09, AB-3: a listener
  forgets across a long silence; at PCM 1x sinc-M's output delay of 36.7 s
  made the pair's silence 40–77 s, and the chain, which waits on the same
  delay, would need about 39 s): "Its delay here makes the pause {n} s:
  too long to compare by ear". The pair's round plays two resumes and an
  end, the chain's step one of each, so one over it in the pair alone
  leaves only the pair's list. The person's own filter over it is kept,
  and the pair's sheet says up front that the pauses around it are about
  that long; each candidate is then held to the bound by its own need. Two
  candidates are not held to it beside each other (a chain's step between
  two of them may be longer). The lead is
  0.5 s, one a sitting (1 s until AB-3's lab evening of 2026-12-08, on
  HQPlayer 6.3.1, engine 6.4.2, through the capture stand: 72 of 72
  pauses held at its start in PCM 1x, PCM 16x and SDM, every mark read,
  P about 0.45 s shorter; a Stop sent once the last sound has left the
  output was tried there and dropped — HQPlayer's end showed ~1.9 s after
  the sound left either way). Every silence of the pair
  played is checked from the same events (0.15 s in PCM, 0.3 s in SDM); a
  fragment whose silence missed plays on (since 2026-12-08, AB-3: until then
  the step was played again), the timings of the filters it played grown
  for the later steps, and each duel keeps the silence it was played at
  (none in the chain) and each side's own (`gap_first_s`, `gap_second_s`:
  in the chain by role since AB-5, the one to beat's and the candidate's;
  in the pair by the order heard);
  the pair's round with a
  miss is answered and kept uncounted, its order heard again first. A pause
  that took hold inside the lead (`mark`) or let the music through
  (`music`) ends the sitting, its answers kept.
- **Since 2026-12-08 (AB-3, B-319).** *Replays*: while a step waits for
  its answer either side or both play again on a tap — the pair's at the
  round's silence at least, the chain's unaligned as its steps; an answer tapped meanwhile is taken once the replay is
  over (`hqp_ab_duels.replays_first`, `replays_second`). *The chain plays
  two fragments every step* — the one before, then the next (the check:
  the one before, then theirs; since AB-5 the one to beat and the candidate
  in a drawn order, the check the same two again) — and the filters its answers can reach
  next are warmed between two steps, never inside one, its screen saying
  so. *Priors* (AB-3; since AB-4 a play decides wherever one can read the
  filter): where the track's key has no mark of this engine build and
  the conversion stays within its rate family, a filter is admitted on its
  mark at the twin key (a 48 kHz track by the 44.1 kHz signal's speed at
  the same multiple, 88.2 kHz by 96 kHz's, its margin the load's ratio) or
  on an earlier build's of the same major (an HQPlayer update leaves every
  mark an earlier build's); the first key that knows a filter decides it
  (this build's twin, then the earlier builds at the track's key, then at
  their twin), a ladder rung a neighbour answered for known by that answer
  (`hqp_load.priors`) — never shown: before it plays, the warm-up reads
  its speed with the benchmark's signal, the meter closed, and writes it as
  a `sitting` sample, read wherever a benchmark point is; one too slow
  there, or unread, leaves the sitting.
- **Since 2026-12-10 (AB-5; the owner's sitting on the master, 0.3.8).**
  *Blind in both forms*: a step of Find my filter names no filter and says
  nothing of which is his; the order heard is drawn per step, balanced in
  blocks of two, and kept on the duel (`hqp_ab_duels.second_first`, delta
  102: the candidate was heard first — `first_name` is the one to beat,
  `second_name` the candidate). "No difference" keeps the cheaper one as
  the one to beat (more than 10 % faster). Nothing is said mid-sitting on a
  pick and nothing is written to HQPlayer: the result names the filter
  preferred, or the lighter one "no difference" left, with its cost beside
  his, and "Make it my filter" writes it (`/api/hqplayer/ab/adopt`); "Keep
  mine" writes nothing, and is the first button wherever the sitting was
  cut short (a Stop, a break) or only "no difference" was heard. What a
  step draws gives nothing away either: its dots count every step played,
  the focus check like any other, with no total; each side's own silence
  is not shown (his filter's would recur from step to step), and "Long
  pauses…" stays once said. *The sheet opens on the passage and the form*, no
  play before it. *The warm-up runs after Start*, over what that choice
  plays: the pair's two (a second that cannot keep up is refused in words
  that name it and its measured speed), or the chain's candidates; one
  HQPlayer refuses to set (its SetFilter answered with an error — at Start
  or in a warm-up between two steps) leaves with HQPlayer's own word, and
  the rest goes on, those timed before it still held to the pause's bound;
  any other failure there (a speed play's Status gone quiet among them) is
  no filter's own and ends the sitting. A speed play that stops without
  having moved is started again, once, as the benchmark's point is; only
  one that stops again, a Play HQPlayer refuses, a start that never came or
  a Status that names no source leaves its filter as unread ("Its speed could not be read here just now", with "Try it"); a
  speed play cut short once it ran (stopped, starved, silent: "not the DSP
  falling behind") is no filter's own and ends the sitting. HQPlayer failing inside the test,
  after an answer, ends it with what was answered shown as a Stop's is (in
  the chain "Keep mine" first) and why it ended; where HQPlayer did not
  take their filter back the result or the break says so — not answering, or
  refusing it — and offers no pick; a pick HQPlayer refuses at "Make it my
  filter" is not said as made. A word
  under the form says first how long getting ready takes, as a range, and
  how many filters are measured first — the 10th to 90th percentile of
  this HQPlayer build's own measured plays in the mode
  (`hqp_dsp_samples.init_s + settle_s`), 11–21 s a speed play where it has
  none, 2–6 s a timing play — never one figure, on the warm-up's screen
  either ("About 1 to 3 minutes left"); before his filter's first play the
  rate is not yet the one that plays, so it says "up to N filters".
  *Proof, not guesses*: what is known only chooses and orders candidates; a
  filter is left out as too slow on its own speed alone, measured in this
  warm-up or held as a mark at this key (what else takes one out is its own
  play's too: the rate it plays at, its start, its pause, HQPlayer's
  refusal to set it), and each one the warm-up left out is
  listed once before the first step with its reason and, when too slow,
  its speed beside the line that keeps up ("Runs at 0.8× here, measured
  just now; it needs 1.0×"); one a later warm-up between steps leaves out is said with the
  result. A node that never ran the benchmark gets the same sitting, its
  warm-up longer. *The rate is the one that plays*: stopped, HQPlayer's
  rate slot lists a ceiling, and under its adaptive output rate the track
  plays under it, so a sitting read at the listed rate judged every filter
  at a key nothing plays at (the owner's question 4). His own filter's
  first play — the passage, its speed play, its timing play — says the
  rate (Status's `active_rate`); read at another, the context, the marks
  and both lists are read again at it before a candidate is chosen, and
  the sheet says "HQPlayer plays this track at 352.8 kHz, not 705.6 kHz:
  the comparison is at 352.8 kHz." Until that play, a listed rate across
  rate families from the track is said as that, with the way on ("Play the
  passage once"); a local HQPlayer whose adaptive output rate is off is
  taken at its listed rate. A candidate that plays at another rate
  than his leaves at its first play, as before. *A source with no test
  signal* (multichannel, a rate outside the benchmark's entries) has its
  filters' speed read on the track itself (up to 120 s of it; a track
  under 30 s is too short). *Across rate families*
  nothing is measured during a comparison: a filter a prior admits compares
  as before, the others are said with what he can do (an output rate of the
  track's family, or adaptive output rate) — the Benchmark is not offered
  there, it asks only rates of the source's family. *The warm-up's words*
  say what is heard: HQPlayer playing at the bottom of its volume range, the
  level named (−60 dB on a default range), "on a quiet system you may hear
  it faintly" (B-351).
- **The hold.** A sitting holds the output as the benchmark does
  (`PlaybackManager.hold`, label "Comparing filters"): nothing else drives
  HQPlayer, no surface names the filter, no listen is recorded. It drives
  HQPlayer on a connection of its own and taps HQPlayer's meter
  (`hqp_meter.tap`). A play writes the context's slot only (1x or Nx). At
  the end their filter (in the chain too since AB-5: a pick is his only by
  his tap at the result) and their volume are put back; a sitting cut short (the process died, the
  connection went) is put back at HQPlayer's next answer (`hqp_ab.recover`,
  one put-back of a row at a time, over the filter the row set last or was
  sending — `sending`, on the row before each SetFilter goes out, since a
  sitting's first can be a candidate's speed play; a row with neither never
  set the slot — a sitting that died on its first screen, where it waits
  since AB-5 — and has no filter put back; a speed play's signal still playing at
  the warm-up's level is stopped first (AB-3, 2026-12-08), anything else
  HQPlayer then plays left as it is); a DSP
  change from elsewhere, or another controller playing while it sits, ends
  it as left, nothing put back — since 2026-12-09 (AB-4 O6), when another
  controller took it, the filter the sitting set there in place of his own
  is named on the row (`left_on`) and in one report, whose "Put mine back"
  writes his own on his tap alone; a put-back HQPlayer refuses twice alike is
  left to the person, the filter, the volume and Auto's rate named in a notice.
- **Since 2026-12-11 (AB-5b; the live sitting on the lab's HQPlayer 6.4.2
  that day).** *A build's silence is waited out one way.* HQPlayer answers
  nothing while it builds a heavy filter (48 s for one, 153 s for another,
  44.1 kHz to DSD256 there), and the speed play took the link's 45 s of
  silence for a failure: the sitting ended, and with no mark left every
  later one met the same filter. A speed play now waits as a benchmark's
  point does, by the benchmark's own wait and limit
  (`hqp_benchmark._outlast`, `BUILD_LIMIT_S`, on the sitting's link, each
  ask bounded by what is left of the limit so that it is the same minute
  on a 45 s link): a filter that starts inside the limit is read and stays
  — one HQPlayer built and then stopped has its speed play made again,
  once, as a point is; one still silent past it leaves as a start over the
  limit ("Over a minute to start here") and its answer is kept at the
  sitting's key (`hqp_ab_slow_starts`, delta 107; a measurement the
  assistant's role reads as it reads the points, moved with its endpoint
  when two rows of one HQPlayer are folded). That is this build's measured
  start at this key, not a prediction: "no filter dropped on a guess"
  (AB-4) stands, a filter never played here is still played. The sitting
  then waits for HQPlayer's answer — the same wait going on, with no limit
  but the build's own length — and goes on (the mark keeps the silence's
  whole length, `build_end` as a point's). The sheet says, the filter
  unnamed, that HQPlayer is still preparing a filter while the limit
  lasts, and past it that a filter took over a minute to start and is left
  out. A Stop ends either wait at its next ask (the link is not
  interrupted for it), and the warm-up asks nothing more of the silent
  HQPlayer; their filter's put-back is then its to take, owed until its
  next answer as any put-back it does not answer. HQPlayer gone or
  restarted in that build, inside the limit or past it, ends the sitting,
  a "Try it" too, and the mark reads "too heavy here" as a point's; under
  a speed play that had begun to run it ends the sitting the same and
  leaves no mark (that was no build). *Their own filter HQPlayer
  does not play* at the sitting's setting — its Play refused, or stopped
  twice without playing (a modulator that takes no 44.1 kHz source: "No
  suitable output rate" in HQPlayer's log) — ends the sitting at once with
  that reason, where it used to go on to a timing play and end 90 s later
  on a meter that showed nothing; their own silent past the limit ends it
  too, once HQPlayer answers, so that the put-back reaches an HQPlayer
  that takes it — under a "Try it" as well, which plays theirs first.
  *The timing play's side of the same silence*: a candidate whose speed is
  known at the key has no speed play, so its first play in a sitting is
  the warm-up's timing play, where a build past the 90 s bound
  (`FIRST_FRAME_S`) ended the sitting on a meter that showed no frame, no
  mark left. HQPlayer silent through the bound is that start's own
  answer — the same mark, leave and wait — by one rule in both forms: an
  ask whose answer wait ends at the bound goes unanswered. The pair's is
  its Pause, sent at Play's answer; the chain's a Status, asked 45 s from
  Play with no frame yet and waiting what is left of the bound, as the
  build wait bounds its asks (the design session, 2026-12-11: asked at
  the bound it waited the link's 45 s, and a build of 90 to 135 s answered
  it, unmarked). With no frame at the bound (the pair's: 90 s from its
  Pause's answer, as before) from an HQPlayer that answered within it,
  what it says then decides, never the meter's silence alone. Silent
  then, for the link's whole wait, it did not start either: the same
  mark. It answers that it is
  still building (an Embedded: `hqp_benchmark._building`): the benchmark's
  `unstarted`, which an output that stopped starting anything answers too
  and which a sitting asks again — the filter leaves this sitting ("Takes
  too long to start here to compare it"), their own ends it, and nothing
  is kept, as nothing is of an Embedded's speed play still building at the
  limit (the filter leaves unread). Answering and playing, its frame is
  waited for a little longer and the start is the timing's to say (the
  same leave: a late frame is not a build); stopped, or playing with
  nothing on its meter, ends the sitting as before. *What reads the
  mark*: `hqp_load.headroom`'s `refused`, beside
  the benchmark's points (the filter and the shaper pickers, the sitting's
  screen), and `hqp_load.priors`' `heavy` (a twin's key or an earlier
  build's that met it keeps the filter out of what a sitting plays on its
  own). A start's answer (`slow_start`, `too_heavy`) — a comparison's mark
  or a benchmark's point — holds beside a measured speed: a speed read at
  a listen says nothing of how long the build before it took; the picker
  asks before such a filter is chosen, and a sitting leaves it out. A
  benchmark's own answer at the same key since (measured, refused, a start
  of its own; not a rung a neighbour answered for) takes a mark back; under
  an automatic output rate its points are keyed by the rate asked (0), a
  mark by the rate that played, and none does. A run asks no key that
  listening has covered, so the mark of a filter listened to at its key
  stands for as long as that HQPlayer build does — as the benchmark's own
  slow start there would. *A phase left is not gone
  back to*: a warm-up that failed set the first screen again before the
  sitting was ended, and the sheet showed it, Start and all, for as long
  as the put-back waited. The first screen is set by what goes on at it —
  a warm-up that ended, a refusal said on the sheet — never by what
  failed: Start's warm-up, a "Try it" and ▶ Play alike.
- **What is kept**: `hqp_ab_sittings`, `hqp_ab_duels` and `hqp_ab_slips`, the person's own
  record under the track's context (mode, slot, a conversion across rate
  families) — in the node backup and its life-data merge, never in the
  sync, carry, the share export, the seed or a support bundle; "Forget
  this library" removes its sittings. The filter picker shows "your pick ·
  N" from them, in the current track's context only, never re-sorting.
  `hqp_ab_slow_starts` is a measurement of this computer's HQPlayer, kept
  as the benchmark's points are: in the node backup, never merged.

## Usage

### Integration with Sautium

Application code does not talk to this client directly. HQPlayer is one
`PlayerBackend` (`backend/playback/hqp_backend.py`) behind the playback
manager: the canonical queue holds track UUIDs, the HQP backend mirrors
that queue into HQPlayer's playlist, and each slot is opened the way the
active HQPlayer can reach it (`HqpBackend._uri_for`): `media_files.file_path`
for a rip here — by path on this machine, as a stream anywhere else —
and `hqp_library_files.hqp_path` for a copy in that HQPlayer's own library.
`tracks.id` identifies the music, the file row identifies the bytes
(CLAUDE.md § Data Model Conventions). A phantom track has no file and
resolves to a stream through the media proxy instead.

The client's own calls are documented in `backend/hqplayer_client.py`.

### Where HQPlayer runs: file access (read off the address, since 2026-09-28)

How an owned track is handed to HQPlayer is not a setting — it follows
from the endpoint's address (`playback.hqp_backend._stream_mode`,
`hqp_library.is_here` as the link decided it, § "Finding HQPlayers"): an
HQPlayer on THIS machine — `localhost`,
`host.docker.internal` (the Docker host), one of the node's own addresses
or names — shares its disks and gets a `file:///…` URI of the stored path
itself (on Windows `file:///<drive>:/<music folder>/…`); an HQPlayer anywhere else — a Desktop on another computer, an
Embedded box on the LAN — gets `http://<our LAN address>:8830/file/{token}`
on the media proxy, the same URLs a DLNA renderer gets. A mount mode (the
same path under the root HQPlayer mounted the library at) existed for one
day, 2026-09-27: the bytes are the same either way and the share is an
extra setup on the HQPlayer side, so it went with its setting
(`hqplayer.file_access` / `library_root`, migration 031). It returns only
if Sautium ever scans files over the network itself.

One file is handed to an HQPlayer on this machine as a stream too: a `.fla`
(since 2026-12-24, `hqp_backend._as_stream`), a FLAC under a suffix no one has
seen HQPlayer open by its path. The media proxy says its type.

**Streams go under the stream contract (since 2026-11-29), and its
length rule (since 2026-12-01).** Every URL of the media proxy HQPlayer is
handed — an owned file to an HQPlayer on another machine, a CUE slice, a
track with no file here, the benchmark's and a comparison's signals — carries
the word `stream` before its path (`/stream/file/{token}`,
`streaming.proxy.stream_url`; a part of the path, as the token is, which
HQPlayer names back as it was given). Its `GET` is answered by one rule
(`streaming.proxy.carries_length`): **with its length when the stream is no
longer than HQPlayer's own buffer for the format it decodes, with none when
it is longer** — no `Content-Length`, no `Accept-Ranges`, a `Range` header
unread, the connection closed at the body's end. The reason is HQPlayer's
HTTP reader (read by its own requests on Desktop 6.2.1, engine 6.3.3, on
Windows and Linux). Told a length, once it has read it, it drops what it has
not yet decoded, asks for that tail again by `Range`, counts the answer from
zero and asks once more from the wrong place (`Stream of size … terminated at
… - retrying with offset`, `ReadFLACErrorCB(): lost sync`, then `416 for range
request`, `FLAC__STREAM_DECODER_SEEK_ERROR`, `Stop request (reset)` in its
log) — but only where the stream is longer than its buffer. Told none, it
plays a longer stream whole, and does not open a shorter one at all
(`corrupted metadata block` and the track skipped; or `Skip(): not seekable!`
and a reset). The two are exact complements at every size read: 0.75–1.22 of
the buffer, both ways, at 16/44.1, 24/44.1 and 24/96, and for an opening from
a second (measured 2026-12-01). The buffer is what HQPlayer's log
states at every opening, `Stream buffer <bytes>/<read size>`: its FLAC reader
5 s of the decoded PCM (rate × channels × bytes a sample — 882 000 bytes at
16/44.1), its WAV reader 10 s, its DSF reader 10 s of the DSD bytes (DSD64
read), its MP3 reader 400 000 bytes whatever the stream; a format whose
buffer was not read is told no length. The line itself was read to the byte at
16/44.1 (measured 2026-12-01): 873 180, 882 000 — exactly the buffer — and 890 820
bytes; the first two play only told their length, the last only told none, so
a stream of exactly the buffer is told it. A DSF told its length is read with
a range for its ID3 tag at the end first, and HQPlayer retries near the end
(`terminated at … - retrying with offset`) — it plays whole. **HQPlayer 5
takes the same rule** (Desktop 5.17.3, engine 5.36.3 on macOS, read
2026-12-02): the same buffer for a FLAC, a shorter stream told no length not
opened — whole or from a second —, a longer one told none played whole; and
its reader keeps a long stream told its length whole (one request, no tail
asked again): the tail's re-range by the count is HQPlayer 6's alone. The
rule tells no long stream its length, so one rule serves both. Before the contract a streamed track lost one FLAC
frame (about 0.1 s) a few seconds before its end, and often stopped there;
under its first form (no length for any stream, 2026-11-29) a track shorter
than about 5 s of PCM — an interlude, a skit — was skipped. A track opened by
path never met either.

HQPlayer cannot seek in a stream it was told no length of
(`FLAC__STREAM_DECODER_SEEK_ERROR`, and it stops), so **a start at a second
on a streamed entry is the entry opened anew**: the node tells the proxy the
second for the entry's next opening (`MediaProxy.begin_at`, spent by that
opening's `GET`) and sends `SelectTrack` and `Play` with no `Seek`
(`HqpBackend._start_on`) — HQPlayer fetches an entry's URL at every start, a
playing entry's included. That opening is a stream of its own, its rest, under
the same rule: a rest under the buffer is told its length (its `HEAD` names
it; a range asked of it later is served from its kept bytes). The take is
read from the track's top (`HqpBackend.read`): HQPlayer counts its position
from the stream's first sample, and its length is read from the slot — the
track's own (HQPlayer's is that stream's for a FLAC, but the entry's from its
add for a DSF or a WAV). **A take is read at a second only when the opening
it plays carried the word** (`MediaProxy.opened`): an opening of the same
stream with no word after it — HQPlayer opening the entry again from its top,
as the start's own Play did after an opening that failed (2026-12-01) — is a
take of the track from its top. That covers the person's seek, a resume at a
spot, a take-back, an output switch's "at its second" and the resume after a
DSP change. Which entry a seek opens anew is read off HQPlayer's own playlist
in the same command sequence (`HqpBackend._seek_on`), and an entry of the
node's handed before the contract — its length HQPlayer was told — gets
HQPlayer's own Seek. Paused on a streamed entry, a seek sends nothing: the
paused take reads at that second, and the Play that resumes it opens the
entry there; while HQPlayer rests stopped inside that start (a filter it
builds), the slot reads as loading at its second, and the listen goes on —
one row (`HqpBackend._restart`). (A Stop before every start from a rest,
2026-11-30, came out on 2026-12-01: the failures it was for were streams too
short for HQPlayer's buffer, not a pause.) A seek made while HQPlayer still
opens a start of the node's moves the second that start begins at; while it
opens an entry by itself and names no place yet, the one entry that holds the
stream is opened anew — where two hold it, or it names nothing at all on an
HQPlayer handed streams, the seek is refused in words. HQPlayer's own Seek is
never sent to a stream under the contract. The second the proxy holds stands
only with a start that went: one HQPlayer was never sent or refused takes it
back, and one whose take never came — HQPlayer plays another entry by a newer
take — is over at that reading.

The proxy serves from the second by the source's own bytes, nothing decoded
(`streaming/from_second.py`): a FLAC (an owned file, a cut, a buffer) from the
frame that holds it, a DSF from the block, a WAV of the plain layout from the
frame — the take is read from the second that frame or block truly begins at.
Nothing else begins at a second: HQPlayer keeps the reader it picked for an
entry at its add, and an MP3 entry fed a FLAC at a later opening ended in 8 ms
("MP3 stream format changed", 2026-11-30). So **a file that is no FLAC and no
DSD is handed to an HQPlayer on another machine as a cut of all of it from its
add on** (since 2026-11-30; `hqp_backend.as_handed`, `transcode.cut_path`):
16- and 24-bit PCM (WAV, AIFF, APE, WavPack, TTA) as a FLAC, losing nothing; a
lossy source (MP3, Ogg) or a float one as a WAV of the plain layout — `fmt `
of 16 bytes and `data`, which HQPlayer opens as a stream (ffmpeg's own WAV
carries `fact` and `LIST` chunks it skips by a seek, and does not open) — of
32-bit float samples, the decoder's own: nothing clipped above full scale,
nothing truncated (2026-12-01; until then a 24-bit FLAC that clipped them);
a 32-bit integer source as such a WAV of its integers, lossless (FFmpeg 9
writes a 32-bit FLAC only as an experimental format; the image's FFmpeg 4.4
until 2026-12-20 and Ubuntu's flac wrote none). A FLAC cut's frames are the
encoder's: FFmpeg 4.4 wrote 4608 samples a frame at 44.1 kHz (32 768 for
DSD64's 352.8 kHz PCM), FFmpeg 9 — the launchers' (Windows' 9.0.2, the macOS
tools' 9.1) and the images' since 2026-12-20 (IMAGE-FFMPEG-1) — the frame the
decoder or the filter hands it (measured: 4608 from an APE, 4096 from a DSF,
1024 from a generated tone, 1098 after a resample to 48 kHz); each measured
cut was one size but its last frame and decoded clean, and the proxy reads
the size from the file, so a start at a second still lands on a frame's
start. A FLAC cut is made by the fetch
lane before the slot is handed (a start of it waits, the slot loading, as a
start waits for bytes still to come; a long hi-res WAV is encoded whole
first), kept in the transcode cache beside the CUE cuts under its one budget
(1 GB, least recently used first; a cut evicted while HQPlayer still holds its
URL is made again inside that entry's next opening, HQPlayer waiting for it).
**A WAV cut is kept nowhere** (since 2026-12-01): a float cut is about 21 MB a
minute at 44.1 kHz — an hour of MP3 would pass the whole budget — so every
opening of it is served as ffmpeg decodes it (`transcode.wav_stream`), from
its top or from the second (ffmpeg's seek before its input, which gives the
frames after that one exactly: read on MP3, Ogg, Opus and WAV; an MP3's first
30–70 ms after a seek are its decoder starting there), ffmpeg stopped when
HQPlayer's connection ends, or when it writes nothing for 60 s while it is
read (a source on a stalled share; since 2026-12-02). Where ffmpeg gives fewer
frames than the count — a decoder whose seek was not read (APE, TTA, a VBR MP3
with no Xing table) — a shortfall up to a second is made up with silence and
said in a warning, so the stream ends where its header says; past a second it
is an error. Its header names its size to the frame: the lane
decodes the source once before the slot is handed and counts the frames
(nothing kept; a container's duration is not it — an MP3's counts its
encoder's delay and padding), so HQPlayer reads the same header a file of it
would have. A lossy or float file too long for a WAV (past RIFF's 4 GiB:
about 3.4 hours of float stereo at 44.1 kHz) goes as it is: HQPlayer decodes
it, and it does not begin at a second (its seek refused in words). The count
lives with the backend: a restarted one counts again,
once a file, the lane, a `HEAD` and a `GET` asking it together waiting for one
decode (an hour of MP3 is several seconds on the development laptop, tens on a
Pi) — another file's askers never wait behind it. A WAV cut
under the line is decoded whole into the opening's answer, told its length. A
consumer outside the stream contract asking such a cut (a renderer handed a
lossy file's CUE image of one track) gets the FLAC cut DLNA and the browser
share. A DFF and a DSD WavPack go as they are and do not
begin at a second: their seek is refused in words, as a seek in a buffer that
is no FLAC is. The same file queued at two slots has one URL:
there a playing HQPlayer is stopped before a start at a second, so its own
advance onto the other slot cannot open that one from the second (paused or
stopped, it advances onto nothing). After a node restart under such a take,
the second it began at is read back from HQPlayer's own word — the length the
stream's header says from its top less the length HQPlayer reports, where the
two differ by 1.5 s or more (the grain of that length below a second is not
known) — for a FLAC file, a CUE slice's cut or a FLAC cut of all of a file
whose kind this backend knows; any other take found so (a DSF's or a WAV
cut's — HQPlayer's length of them is the entry's from its add —, or a FLAC
cut's whose kind a restarted backend learns only when the lane asks again) is
read from its top. Two more limits are known and kept:
a CUE slice of a lossy source is still a 24-bit FLAC cut, a peak above
full scale clipped (the slices keep the road DLNA and the browser share); and
the same file queued at two slots, HQPlayer's probe of the new entry in the
moment between a start from a second and its first reading ends that take's
reading at the second — it reads from its top. And a DSF on HQPlayer 5 was not
read: its DSF line is taken to be 6's (10 s of the DSD bytes) — a DSF under it
is rare.

Three limits come with it. A seek made in HQPlayer's own window, or by any
other controller, on a streamed entry stops playback: the node's seek is the
one that works (and HQPlayer's own Previous counts its "first seconds" of a
take begun at a second from where that stream began). A stream told no length
is one connection, and its end is the track's end to HQPlayer: a node
restarted under such a track ends it where HQPlayer had read it to. And a
playlist HQPlayer kept from before the contract is no mirror of the queue:
the queue is handed again at the next play press.

CUE slices (a cached FLAC cut), m4a (transcoded to FLAC in memory — HQPlayer
decodes neither AAC nor ALAC) and phantom previews are http URLs either
way; for an HQPlayer on another machine so is every owned file — a FLAC, a
DSF and a DFF as they are, any other format as a cut of the whole file, a
FLAC or a plain WAV ("Streams go under the stream contract" above). The address inside a media URL is chosen for the machine HQPlayer runs
on (`streaming/media_host.py`, shared with the DLNA output): a name for this
machine keeps `MEDIA_PROXY_ADVERTISED_HOST`, any other host is resolved and
handed the local address on its network. Owned-file tokens are an HMAC of the
path under the node secret, so they are the same after a backend restart and
the playlist a remote HQPlayer still holds keeps resolving.

The playlist canary (`_judge_mirror`) and adopt-on-attach read HQPlayer's
playlist back through the same rules — a `file://` URI with HQPlayer's
percent-escapes undone (the stored path, or the path of a copy in its own
library), a `/file/{token}` URL through the proxy's registry — so both
work whether HQPlayer opens paths or is handed streams.

**What plays is checked on every status tick, not by the canary.** HQPlayer's
`<Status>` names the entry it reads (`<metadata uri>`, sent to an
unauthenticated client by Desktop 6.2.3), and `_playing` resolves it against
one view of the queue (`CanonicalQueue.view()`: items, version and whether a
mutation is in flight, read together) to the slot it is, nearest HQPlayer's
index first. A slot is the entry when either says so: the hand-over ledger —
the track Sautium handed that URI for, still right after the slot was re-bound
to another copy — or the URI itself by the same rules, a `/preview/` stream by
its session's track, an m4a transcode by its file. A CUE image whose cut
failed is handed for every slice, so the ledger alone would name the last one;
the path keeps the slice at HQPlayer's slot. A token counts only at the
address this backend hands HQPlayer: another node's media proxy or a NAS URL
with `/file/` in its path is foreign. The status carries the item it found,
and the manager reads the slot off the item: a mutation that committed between
the two looks cannot make an index name another track. An entry that is not in
the queue (a file played from HQPlayer's own GUI, another controller) is
external playback (slot 0) from its first tick: no listen, no Last.fm call, no
DSP sample, the benchmark holds back, and the listen that was open ends there —
unless another controller cut it: it leaves its spot, which the status names
instead (the spot, above; on a DLNA renderer the same spot, which Play loads there
and a Seek moves, since 2026-11-01), and the play tracker holds that listen as a
pause holds it (`taken`, since 2026-11-09), none of the other
controller's seconds counted, until the output plays an entry of ours again. Taken
back at the spot, the same listen goes on: one history row, one scrobble at the
usual line, no second now-playing. Another track started instead ends it at its
own seconds, and so does its track leaving the queue. The hold begins already at
the other controller's Stop on our playing entry, before the tick that judges it:
a stop the node did not send, its entry still queued, the listen not ended by then
(above), its take not moved by HQPlayer itself: on HQPlayer 6 the take tells
HQPlayer's own end or advance (it moves with no command of the node's, and the
playlist read at that tick is the node's own) from someone's Stop (it stays), and a
reading whose position never moved is no listen (a start HQPlayer refuses after
one playing answer cut nothing). A stop nothing explains holds it so until the
node's next word, as a pause does — the person's Stop in HQPlayer's own window,
HQPlayer's own on an error; HQPlayer 5, which names no take, until the track could
have played out. On a renderer the hold ends once a load of ours hands it our URI,
or once it plays a URI of ours again by itself (below);
while another controller holds the renderer a Stop or a Pause sends it nothing and
ends a take-back of ours still on its way, the takeover's spot standing at its
track's slot as the queue stands then — and one that lands while our URI's
hand-over is on its way leaves our track held paused at its second, as a switch's
spot is.
Three ticks give no verdict and are not emitted. One is the tick on which
HQPlayer opens an entry: PLAYING at track 0 and length 0, with the URI already
named; a listen opened there froze a length of 0. Another is an entry the
queue does not hold at the slot HQPlayer's entry names (through the layout:
the queue without its gaps) while a mutation is in flight — unless the
asker is the backend's own mirror step, whose mutation it is. The third
(since 2026-11-01) is an entry nothing names (no URI from this build, a
stream token of an earlier session) in a playlist said to be the queue's,
while a mutation is in flight or a take that moved with no command of the
node's is still unread against the playlist: the layout's slot may be another
controller's stream there. Sautium's
own mutations mirror into HQPlayer before the queue commits them, and every
queue mutation of the manager runs inside `CanonicalQueue.mutation()`: a
replace plays its first track before its commit, and a removal shifts
HQPlayer's index first. While a mutation is in flight the canary judges
nothing either, nor a read the mirror's state changed under (a loss its
stale "in step" would undo), nor a Status and a playlist with a change of
the queue or a playlist edit of the node's between them (since 2026-12-19,
B-502: the queue's version and the link's count of edits sent are taken
before the Status, checked after the playlist — a removal before the entry
read and one of that entry, both landed between the two reads, had the
node's own edits judged drift against the Status from before them; a
playlist read amid a sequence of the node's that changes no slot, a
removal sent and its add not yet, drifted it for a tick), and its
verdict comes before the slot is read, since the fallback rests on it. A verdict is kept per (entry, its place, the slot the
layout names, queue version, playing or not): a foreign entry played for an
hour is looked for once. A stopped HQPlayer's slot is named the same way, by
what its entry is — never by its place in a playlist that is no mirror.
Until 2026-10-04 the slot came from the index alone and only the canary (every
30 polls) caught an external edit, so for up to half a minute such a file was
tracked and scrobbled as the queued track at that index; and a queue holding a
slot HQPlayer drops (one it cannot open) went untracked while the canary said
drift. A build whose status names no entry, or a stream token of an earlier
session, leaves the layout's slot standing while the playlist is the mirror —
external (playing) or no slot (stopped) while it is not, and no verdict while
a queue edit is in flight or a take that moved with no command of the node's
is unread (above); that take has the playlist read at its tick (the mirror's
state, above — since 2026-11-01). A DLNA renderer has no playlist to
read: a URI it names, on the poll or in an event, that is none this
attachment handed it — no CurrentURI, no NextURI — is another controller's
(since 2026-11-01): external at slot 0, the node's load let go, no track end
and no advance of the queue for it, nothing sent to the renderer; a stale URI
of the node's own, named for a tick after its own load, stays its own. A play waiting for
its slot's stream ends at such a takeover — a URI the renderer moved to after the wait
began, other than its track's or its transport's as the wait began, read in an event or
asked of it at the stream's landing: what it held before the person's word is none, and a
take-back asked while another app played on it outlasts that app's own next track. A
controller past UPnP may leave no URI of its own to read: a DLNA renderer under Roon's RAAT says
our URI paused at its second (Roon coexistence, 2026-11-02), and the node keeps the renderer's
word — paused, its Play resuming our track — said as the renderer's when the node sent no
Pause ("Paused on ‹renderer›", since 2026-11-09): its own remote, or another app; a toast
says so once on every open page (since 2026-11-11, "Output events" below). A takeover read
within the end's slack of our track (the last 3 s, what a Stop there reads as finished)
finds a track that counted as played: no listen is held and the spot is the slot after it,
at 0, none at the queue's last slot (since 2026-11-11, as on HQPlayer). A URI of
ours the renderer plays again by itself while another controller held it (its own controls
resuming our media) is ours again (since 2026-11-09): the external state
ends, the node's Pause and Stop reach it, the listen held at the takeover goes on from the
takeover's second until the position poll reads the renderer's own — another slot's, the next
it had armed, from that stream's start. The slot is the one its token names (the quality tier
it was handed in and an Opus seek's `?ss=` aside) — every lookup of a slot by its URL goes by
the token so, a queue edit after ours again included; a track queued twice is ours again at
the takeover's own slot, else the nearest, the one after first (the next it had
armed). A URI of ours an earlier attachment handed is ours too (since 2026-11-09): one whose token names no queued track — a track since removed — is
ours at no slot: the external state ends, the node's Pause and Stop reach it, Now Playing names
it by what the renderer reports of it with no slot, no listen of it is kept, its end advances
nothing, and the next Play loads the queue's slot; Next and Previous count from that slot, as
from a track the queue let go playing out — Next loads it, Previous the one before (since 2026-11-10). A take-back of the person's under way — its load, or its wait for the slot's stream
— is the newer word: nothing is ours again meanwhile.

**A restarted HQPlayer gets the queue back.** The status poller
notices HQPlayer coming back — HQPlayer ended a connection since its last
answer (closed, reset or refused it: a restart drops the connection; a
reconnect of our own after a silence is no return), or the first answer
after failed polls (a power cycle, a restart that takes longer than one
poll; that second shape was missed until a live Pi reboot on 2026-09-27) —
reads the playlist at once and, when it differs from the queue, marks the
mirror lost; HQPlayer, back and stopped, takes the queue afresh at once (the
mirror's state, above), and the play press rebuilds whatever is left. Only a
return with a restart's evidence is read so (since 2026-12-10,
SUITE-FLAKES-2, B-338): on HQPlayer
6, its take counted afresh (`track_serial` lower than the one read last: a
restart between two polls, after the node dropped its own connection at the
poll's wait, refuses nothing and ends nothing); where HQPlayer names no take —
HQPlayer 5, or none taken yet — a connection it ended, or a burst of polls it
did not answer — the one the node says it is not answering after
(`STATUS_FAILURE_THRESHOLD`: a hang the person ends by a restart); and the
reads an attach or a
build whose held answer broke leaves due. A take that counts on is HQPlayer's
word that it never restarted, whatever connection was lost meanwhile (since
2026-12-25; asked of an empty playlist alone before): a moment without the
network stops no music between two tracks, and leaves the node's own tracks in
the order a person gave them in HQPlayer's window. A restarted HQPlayer that took as many entries as before until the
node read it counts on by that number, and is judged as no restart. Fewer answers late on the
connections it kept are HQPlayer
slow, not restarted: what it holds is judged as at any canary tick (a
playlist of the node's own that is neither the queue nor what the node left
drifts, a mirror lost by a
refusal stays lost until the next press); read as a restart, it handed a
mirror lost by a refusal to a stopped HQPlayer, no press asked. Nor is an
HQPlayer that plays or pauses one that lost its playlist: it is judged as at
any tick (since 2026-12-26). A
playlist read back so that holds an entry the node never gave HQPlayer is no
restart (since 2026-11-09; at an attach to a stopped HQPlayer too, since
2026-12-23): another controller's — Roon's
cycle went on while HQPlayer answered nothing past the client's timeout, a
heavy engine's Stop — so the mirror drifts and nothing is sent, a mirror lost
in the silence (an add owed, an edit's hand-over) too, its reconverge given up;
only an empty playlist, or one of the node's own, is a restart — and an
empty one whose take counts on from the one read before the silence is Roon's
Clear read before its add, and drifts too (since 2026-11-09, the design
session's evening note).
HQPlayer 5, which names no take, and one that had taken nothing yet to count on
read an empty playlist as a restart still where the return carries a restart's
evidence; back from answers late on the connections it kept, an empty playlist
drifts on HQPlayer 5 too (since 2026-12-10: a kept connection is evidence of no
restart). A tail mirror
whose tail still holds — HQPlayer's own entries before the one it reads — stays
the node's: lost and reconverged at a return that may be a restart, kept at one
that is not. The reconverge holds to the same
rule whatever road lost the mirror (an add HQPlayer owed and carried out into
Roon's playlist, no return at all): an HQPlayer whose playlist holds an entry
the node never gave — in a mirror lost from anything but a tail, or while a slot
of the queue is gone from it, or with the queue holding none — drifts and is sent
nothing; a tail mirror's own entries beside all of ours are taken afresh as before.
While HQPlayer rests on another controller's playlist so — stopped, whichever entry
it rests on and whatever spot stands — the person's words for the
queue are the queue's alone, as while it plays (the mirror's state, above). The node never writes over
another controller's playback without a person's word. An HQPlayer Embedded in trial mode
stops every 30 minutes and must be restarted — its control port stays open
but closes every connection, which is why the play-intent probe asks
`GetInfo` instead of trusting a TCP connect. Auto-resume after such a
restart is deliberately not done.

**The place outlasts the restart** (since 2026-12-25, B-649;
`HqpBackend._keep_the_place`). HQPlayer comes back stopped, with no playlist
or, a Desktop, with the one it had saved. Whichever it holds, the spot is the
last place the node knew: the track and second of the start that was under
way — which is over, and no Play waits for it — else the track and second
read last, a stopped one's from its start; a spot that stands already stays.
So the next Play goes on where the music was, not at the top of the queue. A
start still to go when the restart is read is not sent into a playlist the
restart took (`_found_nothing`): its place stays the same way. One HQPlayer
answered on the connection it came back on is the new run's, and goes on
while the playlist there is the queue. A spot left so, or by a play press
that failed, goes once HQPlayer plays another entry of the node's on a take
the node did not make since — the person's start in its window, or a Stop
that never reached it.

### The HQPlayer library as a catalog source (researched 2026-09-27)

HQPlayer keeps its own library (Desktop: File → Library; Embedded: the web
interface's Library tab, which is also the only place a scan is started).
`<LibraryGet picture="0"/>` returns the whole of it in one line of XML — for a
39 618-file library 7.4 MB in 1.2 s — declared UTF-8 but carrying raw bytes
from tags, so it must be decoded leniently. Schema: `LibraryDirectory` (one per
album folder: `hash`, `path`, `album`, `artist` = album artist, `date`, `genre`,
`composer`, `performer`, `rate`, `bits`, `bitrate`, `channels`, `has_cover`,
`has_booklet`) → `LibraryFile` (`hash`, `name` = file name, `song`, `number` =
track number — absent for ~11 % of files, `length` in seconds, and `artist` /
`date` / `genre` / `composer` / `performer` only where they differ from the
folder's). A track's URI is `file://{directory.path}/{file.name}`, which is how
HQPDcontrol, HQPlayer Client and HQPWV queue library tracks. `LibraryGetHash`
(HQPlayer 6) answers "has the library changed" cheaply. `LibraryGet picture="1"` embeds no
pictures; `PlaylistGet picture="1"` embeds a base64 JPEG per playlist item.
HQPlayer indexes neither m4a/ape nor CUE sheets (a CUE image is one file).
Sautium reads it since 2026-09-27 (`backend/hqp_library.py`): the library of
an HQPlayer on another machine comes in as album variants located at that
HQPlayer — see "The HQPlayer library as a source" below.

## Network Configuration

### From a Docker node
A Docker node reaches an HQPlayer Desktop on its own host as
`host.docker.internal`: every compose file maps the name (`extra_hosts:
host.docker.internal:host-gateway`, all four of them). No address is
configured anywhere: an HQPlayer is picked in the Output picker or added by
address (§ "Finding HQPlayers" below), and `HQPLAYER_HOST` in `.env` is
dialled by nothing (since 2026-11-22).

### Finding HQPlayers (2026-09-28)
HQPlayer has a discovery protocol of its own: a `<discover/>` datagram to
its control port — UDP 4321 — is answered by Desktop and Embedded alike
with `<discover name="STUDIO-PC" result="NA" version="Signalyst HQPlayer
Desktop 6"/>` (what HQPlayer Client broadcasts for; verified 2026-09-28
against both). Sautium sends it unicast, so it crosses the docker bridge
like the DLNA sweep's M-SEARCH, and the reply comes back from 4321, which
the bridge's port-restricted NAT lets through (`hqp_library.discover`).
The Output picker's scan (`POST /api/player/outputs/scan`, on opening the
picker and on Rescan) asks every LAN address for a renderer and for an
HQPlayer in the same breath (`routers/player._unicast_sweep`), and lists
each HQPlayer it heard as its own entry beside the renderers, shaped like
every other row — "HQPlayer Desktop · STUDIO-PC / Online · this computer",
"HQPlayer Embedded / Online · `<lan-ip>`" (`hqp_library.label`: the
product and the name that tells two apart, a box's generic self-name
dropped; the state dot is the box's, the check is the selection; the order
never follows the selection). The dot's word is discovery AND control: an
Embedded past its trial half-hour still answers the datagram while its
control port closes at once: its scan row reads "Found, but its control is
closed" (the scan's `control` verdict), and selected, "Not answering" (the
selected row's live check). A registered box the last scan did not reach at all reads
"Not answering now", its row dimmed (`answering`, since 2026-12-01), and
the scan's own line under the Rescan button says what it looked through
and why a box is often missed. A box whose link refuses the scan's question — it builds or
did not finish a build, answers nothing past a short silence, is lent to
the benchmark, or its link was let go — is busy, not gone: listed by its
registered row as answering, nothing asked of it.
HQPlayer OS is a UPnP renderer as well (manufacturer Signalyst), and so is a
Desktop: a box that answered as an HQPlayer is offered once, as the HQPlayer
— its renderer would be the same DSP with no queue and no filter control.
The match is by `address_key`, never the literal address (since 2026-09-28):
one box answers the datagram on the LAN address and the interface-bound
M-SEARCH on a virtual adapter's (WSL, Hyper-V), and every alias of this
machine is one key — by address the Desktop's renderer was a second row.
Tapping an entry
makes it THE HQPlayer this node drives (`PUT /api/settings/output` with
`hqplayer: {host, port}`; the address is the selection, as a renderer's
record is for DLNA), and the way files reach it follows from that address.
There is no connection editor any more: what the scan cannot see — another
subnet, a box that was off — goes in through **Add device by address**
(`POST /api/player/outputs/add`), shared with DLNA: a bare address is
probed as an HQPlayer first (the datagram, then `<GetInfo/>` over TCP where
a firewall passes only that) and as a renderer second; a full
device-description URL is a renderer by definition.

Every HQPlayer the owner chose or added is an `hqp_endpoints` row
(`hqp_library.register`), one on this machine included — the row is the
device's identity; a LIBRARY is only what an HQPlayer on another machine
has (`has_own_library`, by address), and the sync refuses one on this
machine without touching its row. This machine's aliases — `localhost`,
`host.docker.internal`, its LAN address — are one HQPlayer
(`hqp_library.address_key`): every lookup by address finds the row another
alias registered, and the row keeps the address it was registered at (on a
Docker node `host.docker.internal` for a Desktop the scan sees at the LAN
address) — but where the node shares the host's network, this machine's
row is the loopback's (below). Whether an HQPlayer is this machine's has
one answer, `hqp_library.is_here`, asked by every site — the pick's save
and the start's, the registry's lookup, move and fold, the picker's "this
computer" (a row at one of the machine's addresses only once proven,
`row_is_here`) — and, for the HQPlayer driven, decided by its link at the
link's events alone and read between them (`HqpLink.here`): made, chosen,
attached, a connection made — an address that leaves the machine ends the
connection, and the next one, HQPlayer's return, decides it again; the
chosen link stays the one link for the address it dials (`link_for`), so
the play gate's re-attach is the same HQPlayer's and no caller opens a
second connection to it. A link whose address left this machine, or came
back to it, moves to the key that address gives now at its own events (a
connection made, chosen, attached), the HQPlayer driven keeping its key's
place and a link it displaces retiring; before such an event another alias
of this machine (the loopback row's library requests) asking for its link
moves it too and gets one of its own — this machine's loopback is never
handed a link dialling a box that now holds the address (since 2026-12-10,
B-368). Moved that way, the link's `here` waits for its own next event (an
address that left ends its connection; the next one decides). The chosen
link dials the address saved, whichever alias made it (`selected`, as
`choose`), so it moves with the pick's own key. The
way files reach HQPlayer, the hardware stamped on its row, its log's place
and the host agent's watch read the link's answer, never the interfaces per
queue item (since 2026-12-10, B-362): where the node shares the host's
network (a launcher, a host-networked Docker node) an address is this
machine's while it is on its interfaces now or is the loopback, never by
the Host guard's set, which keeps every address it learned until the
process ends; a name, and every address on a bridged Docker node, the
guard says. There the pick itself is saved as `127.0.0.1`, never one of
the machine's LAN addresses (`hqp_library.saved_as`): the master Pi, moved
from Wi-Fi to the wire, had kept a pick of an address it no longer had. A
pick saved before then is saved so at a start only where its own row — the
row at that very address — proves it this machine's HQPlayer
(`load_hqplayer_from_db`, every start; `pick_proven_here`), or together
with its row when a contact moves that row: a café's DHCP may give the
laptop the address of the box picked at home. The proof is the row's own
hardware: `note_info` stamps `host_cpu`, `host_cores`, `host_gpu` (the
restore's test) only for an HQPlayer this machine's, on a row of the
HQPlayer answering (its name and product), and clears them on a contact
anywhere else. A contact at any of the machine's names — a scan's, an Add
by address, the output's attach (`check_library`) — moves a proven row to
`127.0.0.1`, or folds it into the loopback's row of the same HQPlayer: one
row stays, the one the attached output holds, else the loopback's, with
the other's DSP speeds (the newer at a key both hold), benchmark runs,
samples and A/B sittings with their duels re-pointed to it in one
transaction that holds both rows first, and the attached output told
(`endpoint_forgotten`). A row of another HQPlayer at the loopback has
moved on and gives the address up; a row at one of the machine's
addresses that is not proven is left where it is, said once in a warning,
and never found for this machine (`endpoint_by_address`). One contact at a
time (`_here_lock`), never on a timer (`hqp_library._settle_here`). A
bridged Docker node keeps the address picked and the row where it was
registered (below, "Docker Connection Issues"). The picker says on the
selected row when the node says nothing answers at the address saved and
the scan does not see it there (the live check shows the line,
`data-hqp-gone`). A row is listed
while its box is off, like a pinned renderer;
its `×` in the picker forgets it — the same confirmed goodbye Settings ›
Library offered before 2026-09-28, when the block moved (below). The
mini-player and the status name the selected one by the same label
(`HQPlayer Desktop · STUDIO-PC`).

### HQPlayer Embedded on the LAN
Open More → Audio output: the scan lists the box, or **Add device by
address** takes its LAN address (a Docker node cannot resolve `.local`
names; a DHCP reservation keeps the address stable) — that is all: a box is
not this machine, so it streams. The box fetches from the media proxy — on a Windows host
with Docker Desktop that is the same port forward and firewall allow the
DLNA output needs (CLAUDE.md Security Posture, rule 3); a launcher node
serves it natively on 8832. The web interface (port 8088, default login
`hqplayer` / `password`) is where the library is configured and scanned.
HQPlayer's own "Allow control from network" has to be on: discovery and
control from another machine both depend on it.

### The HQPlayer library as a source (2026-09-27)
HQPlayer scans its own library and answers `<LibraryGet/>` with every
directory and file it holds, tags included — the whole library as one line
of XML (39 618 files, 7.4 MB, 1.2 s from Desktop 6). `backend/hqp_library.py`
brings it into the catalogue as **album variants located at that HQPlayer**
(`album_variants.location = 'hqplayer'` + endpoint, files in
`hqp_library_files`, media_files' mirror without bytes): a copy of an album
the HQPlayer holds — a disk on an HQPlayer Embedded box, a share it mounts,
a hi-res subset copied there — is one more variant, like a CD rip next to a
vinyl rip. The entries go through the scanner's own import
(`scanner.import_metadata`), so an album a local scan minted gains a
variant instead of a twin and keeps its analysis and history; the canon
reads the `owned_files` view (a file here or one the HQPlayer holds) and
stamps recording MBIDs on both file tables. An album only the HQPlayer holds
plays natively there and streams like a phantom elsewhere; its tracks count
as owned for the gates. Playback (live on the Pi, 2026-09-27 late): when
that HQPlayer is the output, the album page offers only its copies and
`play-album` queues them as `kind: "hqp"` items HQPlayer opens itself —
`file:///media/<volume>/…` straight from its own disk, no proxy, the play
tracker keyed on the track UUID; the drift canary and the playlist adoption
recognise those paths; the album page renders such tracks as held rows that
play by track UUID (`play-entities`), and the engagement gates (the sync's
core, the similars backfill, owned-vs-phantom) count a held file as owned
through the `owned_files` view. On another output the same album streams
like a phantom (the copy is left out of the pick). The same night the rule
reached everything that means "owned": the artist and genre pages (albums,
counts, popular tracks by the output's copy), the Home shelves, the library
totals (`library_stats`, migration 029), session replay, radio and
play-similar, text embeddings and the lyrics planner (metadata only, so a
held track qualifies), the scrobble canon (a listen lands on a held track,
its length from the held copy), the MB slice tiers, the share scope and the
assistant's prompt; a held album bound to its release group carries the
Cover Art Archive front (`caa.fill_held_album_covers`, after a sync and on
every discography reconcile).

Since 2026-09-28 the library has an identity of its own — an `hqp_endpoints`
row (the owner's name for it, seeded from `<GetInfo/>`; what HQPlayer
reports about itself; the `<LibraryGetHash/>` the last complete sync saw —
since 2026-09-28 the row of every HQPlayer the owner picked, a Desktop's
included, see "Finding HQPlayers") and `album_variants.hqp_endpoint_id`
points at it: the same library answering from a new address after a DHCP
lease is recognised by its hash and the row moves; a different HQPlayer
that inherits the address (name or product differ) is a new library and the
old row keeps its files without an address. An HQPlayer 5 has no hash
(5's protocol has no `<LibraryGetHash/>`; since 2026-12-02): its address is
its library's identity, so at a new address it is a new library — a row of
its own, its files imported again at its first import, the old row kept
with its copies until the owner forgets it. "Imported" is the row's
`last_synced_at`, a 5's included. A friend's streamer brought over
is one more row, imported through the same previewed first import, and goes
with "Forget this library" on its HQPlayer screen or the `×` on its picker
row (`forget_endpoint_id`) — never on its own. The queue survives an output switch, and since 2026-09-28 so does its
playability: the canonical queue holds identities (the track uuid and the
enqueue-time origin, `QueueItem.source`, which no switch touches — since
2026-09-30 only a file leaving the library moves it to a live copy of the
track, or to the track itself), and on every
switch each slot is re-read for the NEW output (`QueueItem.play`,
`playback/substitute.py`, the album page's rule applied to the queue): a rip
here for any output; this HQPlayer's own copy when it is the output — and
preferred there over the rip, as on the album page; else a stream through
the media proxy standing in for a copy the output cannot reach, resolved
lazily a lead window (4 slots since 2026-11-22, 3 before) ahead of the playhead
and landed on the slot as it buffers (`PlayerBackend.slot_ready` starts a
play parked on it — the browser output stands on the slot as "loading"
until then). Switching back to the HQPlayer that holds the copies plays
them natively again, nothing rebuilt. HQPlayer fetches an http entry at ADD
time, so a stream it has not got cannot sit in its playlist: until
2026-11-22 the HQPlayer output took only native copies and a slot only a
stream could serve on it was unplayable there; since, it holds the queue up
to its horizon — the first slot after the one it was handed the queue from
whose stream (or an owned m4a's transcode, a CUE slice's cut) is still on
its way — and each landing there is a PlaylistAdd at the playlist's end
(`HqpBackend._horizon`, `_extend_horizon`); an HQPlayer that plays out the
last slot it holds waits on the horizon in the node, said as loading
(`_at_horizon`), and a tap past it hands HQPlayer the queue from the slot
tapped. A streamed track queued at the tap is such a slot from its start
(source kind `track`). The demo ledger applies to a substituted stream as to
any stream (it reads the way in, `QueueItem.stream_token`).

A queued stream HQPlayer holds keeps its entry when the media proxy's RAM
budget drops its bytes (since 2026-10-31; before, a tap on it, or a tail
repair's re-add, waited out the whole refetch on HQPlayer's control thread —
32.8 s of silence and a busy refusal of the next tap, live). HQPlayer's
probe of such an entry is answered at once from the size and type it was
served with (one whose fetch failed, with the error). Every start of a slot
whose bytes are out of RAM — a tap, Play at its spot, Next or Previous, a
play press's, a word held through a queue edit — waits in the node as the
intent it was asked as: Now Playing "loading" the slot while what plays
plays on, its fetch first in the queue, and it goes once the fetch ends —
the bytes in, or its error met, which its attempt says. A newer word
supersedes it; a Play while it waits is its own; a Seek moves the second it
starts at; Pause and Stop end it (from the API and the assistant — Now
Playing's button waits with the loading), and after a Stop made outside a
queue edit or a play press, Play starts its track. The window ahead keeps
the bytes of a start under way in RAM until HQPlayer reads them, and is not
worked out while a queue edit is in flight. Bytes that land in another size
or type than HQPlayer was told (another provider after a spent demo
listen) are handed to it again: behind the entry it plays, in step or
on a tail mirror; afresh, resting where it rested, when it is stopped;
otherwise by the next hand-over that reads its playlist, and a start waiting
for them goes as a play press. One wait is left, by HQPlayer's own choice:
its own advance into an entry the window ahead has not fetched again, or
one picked in its own window — its GET waits on the fetch while it answers
its other connections.
The library belongs to one HQPlayer, so its one block is at the bottom of
that HQPlayer's screen (the gear on the selected picker row; since
2026-09-28, before that a section of Settings › Library): what this node
holds of it, then chips — Import library before the first import, then
Sync library, Rescan, Forget this library; Cancel while a job runs with its progress in the hint (the library wake
channel, in place). Used rarely, so it sits last; found anyway, because
the guidance trail (`hqp_library`: More tab → the HQPlayer drawer row → the
Import library chip, with the puck) lights while the HQPlayer chosen as the output
runs on another machine and its library was never imported, and retires
once the block was shown, per address. A library of an HQPlayer that is not
the output is forgotten from its picker row (`×`) and syncs once that
HQPlayer is the output — the attach-time re-check follows the output alone. Only an HQPlayer on
ANOTHER machine has a library of its own — an Embedded box, a Desktop on a
second computer; one on this machine, whatever the product, reads this
node's music folder and is refused everywhere (`has_own_library`, by
address like the way files reach it — since 2026-09-28; the rule was
"Embedded only" for a day) — importing it brought every album in as a copy
once (2026-09-27) and was reverted with `python -m hqp_library
--forget-endpoint`. The FIRST import of a library is a previewed
decision (which HQPlayer, how many files it lists, how many of them new
here); after it the output re-checks
`<LibraryGetHash/>` whenever it attaches or a restarted HQPlayer comes back
and syncs only when the hash moved — an HQPlayer 5, with no hash to compare,
is synced whole at its first answer to the node (once a link: not at a hold's
re-attach, nor at a return, which a missed poll is too — each would read the
whole library on the link) and on the owner's Sync, never on a hash's change.
Either is followed only while the box at the address is still the library
synced there (`resolve_endpoint`). A sync never removes rows; "Rescan"
(confirmed) forgets what the library no longer lists and refuses an empty
answer. Measured on the reference library: HQPlayer reads FLAC tags as the
scanner does (99.7 % identical), mp3 tags worse (ID3v1 truncation, encodings,
folder names standing in) — such files become twin tracks without analysis.
A local rip and its copy that the canon had named as two editions of one
release group ("X" / "X (Alt)") fold into one album since 2026-09-27
night, by the rule that names a group's cards (`canon.card_names`, since
2026-12-25; DATABASE_ARCHITECTURE § "Whose the plain title is"): the same
tracks, the same scan tag, a disc marker apart, or most of their songs in
common. The same rule folds
a rip pair ("[Vinyl]" / "[TR24]") and a per-disc split ("Disc 2") that
different tags had kept as rows; a box ripped as CD1/CD2/CD3 folders
under one tag folds on the folder names (a local rip's `disc_number`
stays 1 when only the folder says CD3), and fingerprint titles fold
typography the way the identity does. The import stamps `album_variants.raw_title`
(the scanner never had, since the folder-album migration), and a sync
re-stamps a variant imported without it from the library's album tag.
Inside a folded album, two track rows whose titles differ only by a
featuring credit — "Eyesdown (feat. Andreya Triana)" here, "Eyesdown ft.
Andreya Triana" as HQPlayer read the copy — are two tracks: a file's title
is its tag's, less a remaster note alone (`canon.occurrence.file_identity`,
since 2026-12-02), and "feat." is a distinction, not litter.
The fold that joined them by reading both rows (`fold_credit_duplicates`)
is retired, as a node holding one copy could not make the same decision. An
HQPlayer's file moves between tracks by its row as a rip does, the last
file of a track taking the track whole.
The scan itself starts in HQPlayer's web interface (or by a Digest-
authenticated `POST /library` — an unauthenticated POST is dropped without a
401; leave "Perform analysis" off, it costs ~1.5 min per album on a Pi 5).
A sync reads only what HQPlayer's scan put in its library, and a running
HQPlayer that rescans triggers no sync, so since 2026-11-17 the Library block
of an imported library says one line under its chips: "Added music? Scan in
HQPlayer's web interface first, then Sync library." — for a Desktop on
another computer, which has no web interface, "Scan in HQPlayer first".

### Diagnostics — why didn't it play? (2026-10-02)

Every play intent on the HQPlayer output — play, a jump, next/previous, a
queue replaced with play, a rebuild that resumes, the resume after a DSP
change — is watched as one ATTEMPT (`backend/playback/hqp_diagnostics.py`, fed
by `hqp_backend`): what the slot was handed as (a path HQPlayer opens, a
stream from the media proxy, a CUE cut, a transcode, a preview, a copy in
HQPlayer's own library) with the PlaylistAdd's final answer, every command of
the intent with HQPlayer's answer (the link's client reports them through
`on_outcome`), the status for ten seconds after the first transport command
(state, track, position, speed, buffer fills, the DSP by name) — longer, up to
a minute, while HQPlayer is still making the start: it says it plays, or its
control port is silent, and the position has not moved (a long filter
initialises before any audio leaves: sinc-MGa at DSD256 on a laptop's CPU took
5–7 s, the port answering no Status meanwhile, 2026-10-03; judged at ten
seconds, those plays read `unknown`), or, sent a Play or a SelectTrack, it
says it is stopped with its `track_serial` still the one from before the
command — it has yet to take the start: Desktop 6.2.4, a heavy SDM filter on
CUDA, answered the Play at once and said so until its engine ran
(2026-10-21), where a start it takes moves the serial, one it refuses at once
included (since 2026-10-24) — but where the command found HQPlayer on an entry,
playing or paused, a stop with the serial moved is the tail of that entry and
the build of the next, as on its own advance, and the start goes on
(`Attempt.from_entry`; from a pause since 2026-12-26, B-678: until then a Play
pressed in that stop went as a start of its own, and HQPlayer, on no entry,
played the queue's first track); the serial from before is the latest Status the
poller asked before that command, whichever of its reads asked it (since
2026-11-29: a start tapped inside the poller's first read of an HQPlayer, or
the read of its return, knew none, and such a build was taken for its stop) —
what HQPlayer's meter stream showed meanwhile
(the start signal, below), what the media
proxy saw for that file's token (each request's status, range and bytes —
`MediaProxy.hits`), and, read as it closes, HQPlayer's playlist: whether the
expected entry is in it and whose entry it plays. What it says is said of the
track the start was for (`Attempt.target`; since 2026-12-26, B-678: until then
of the one that had its slot by the close, a radio's or a removal's new one).
A start HQPlayer never
answered — the wait ran out, or its connection ended — is over at its first
answer after, where that finds it stopped, or playing on what it played, with
the take not moved (since 2026-12-26, B-678: until then it stood for under way
up to the minute, and a Play or a tap on that very track did nothing). It is
said unreachable then, the spot stays at its track, and what the person
presses next goes; HQPlayer building it all the same is left to it, as past any
window (`Attempt._unanswered`). A stop, a pause, a DSP change
or a replaced playlist sent through the HQPlayer's link (the
Web UI, the HQPlayer screen, both assistants) ends an attempt as the owner's
— but a DSP change made before its start went, whose build that start waits
out and goes behind, watched still (since 2026-12-25) —
and so does a DSP change made anywhere — it shows in the status, and a stop
HQPlayer makes for its build (6.2.3 on Windows did; 6.2.4 plays on) is that
change, not a failure. A Stop from HQPlayer's own window or another
controller cannot be told from HQPlayer stopping by itself. Two intents may
overlap (a Next pressed while a replace still adds): each one's commands
stay its own steps. A step the link did not send — a newer intent came
first, the output was switched away or lent — ends its attempt as
superseded: interrupted, never "HQPlayer did not answer". The
last 20 are kept in memory (never in the database), and each gets a verdict,
checked in this order — positive evidence before any absence of it:

| Verdict | When | The owner's next step |
|---|---|---|
| `unreachable` | a command never reached HQPlayer (or the play gate's GetInfo got no answer) | start HQPlayer; an Embedded in trial mode stops every 30 minutes |
| `played` | started — the meter's frames, or where none came `playing` with the position moving — on our entry (over http: its token was served) | — |
| `too_slow` | it played, but past start-up `process_speed` < 1 on three ticks in a row (one dip plays through), or the output buffer drained while the input held (`input_fill` -1 = a file, no input buffer) | a lighter filter or modulator, a lower rate (the setting is named) |
| `external` | HQPlayer plays an entry Sautium did not put there | Play here takes HQPlayer back — that stops the other controller (Roon?) |
| `proxy_error` | the media proxy answered 404 (token not registered — the restart race), 500 (file gone, CUE cut failed), 502/504 (provider), 401/403 (a bug) | play again / check the music folder |
| `no_fetch` | an http hand-over HQPlayer never requested (none from the hand-over to 5 s after Play) | same LAN, the firewall for the media port, the Docker forward — host and port named |
| `rejected` | PlaylistAdd or Play refused (HQPlayer's words quoted; "Empty transport" = nothing was taken), or the expected entry missing from its playlist | the file must be readable here; a copy in HQPlayer's library: Rescan it |
| `rate_refused` | taken, then stopped at its start without moving, where the rate check (`backend/hqp_rate_check.py`) names why — the filter HQPlayer ran, by the ratio class HQPlayer describes it with and, on an engine of 6.2.4's major, the rule drawn from what was measured there: a filter described "up" under the track's rate (sinc-M aside; one HQPlayer stopped will stop, one not tried may — sinc-Mx too, since 2026-10-23), FFT or FIR at 1:1; a DSD track by the PCM rate HQPlayer's log names it converted the track to, never by its own (PCM mode only, since 2026-10-21); in SDM first the modulator, at a rate the atlas as published (the shipped file, its release dated) measured it refused for the track's family; with the adaptive output rate on, the cause HQPlayer finds no output rate for (no rate of the track's family listed, the family's rate above the chosen one, the modulator refused at all under it; since 2026-12-05, HQPlayer's "No suitable output rate" line quoted); with it not known and no line read (an HQPlayer on another machine), both rules, the adaptive one as checked, each way out under its "if", and a chosen rate of another family than the track's (since 2026-12-15, B-465) — or HQPlayer's log names a refused rate combination (its line quoted, attributed to nothing); judged at HQPlayer's first stop when the check names a cause without a hedge — a hedged one, the adaptive output rate not known, an "up" filter not tried, and a DSD track's, at the window; HQPlayer's own advance at its deadline, or at once on its log line here | a filter HQPlayer describes as Any, the adaptive output rate in HQPlayer's own settings, a rate of HQPlayer's list every track still to play reaches (named only when every one is refused, all of one family); after an "up" filter's stop, a filter described without "up", or the track's own rate or a power-of-two multiple of it (a DSD track: twice the rate HQPlayer converted it to, or a higher power-of-two multiple); after a 1:1 refusal, another filter or rate; another modulator or rate; with the adaptive output rate on, “48k DSD” turned on, the family's rate as the output rate, another output rate or modulator; with it not known, each of these under its "if" — the highest rate of the track's family HQPlayer lists, if it picks the rate itself |
| `not_played` | taken (bytes served, or a path) but never `playing`, or it stopped again | HQPlayer's log, the DSP line |
| `unknown` / `interrupted` | nothing explains it / another action took over first, or HQPlayer stands paused at the end: in its own window, or a Next it took while paused (since 2026-12-26) (not counted) | HQPlayer's log |

The brief's order put the proxy before positive evidence and drift last;
measured traces show why not: a Next onto a track HQPlayer pre-buffered for
gapless sends no GET, a stream-mode PlaylistAdd refusal usually means the
add-time fetch could not reach us, and with another controller in charge our
file is never asked for. A failed attempt rides the status as `diagnosis`
while HQPlayer is not playing: one toast with its Why? — a lasting one, on
screen until its close or until the status offers the diagnosis no more
(since 2026-11-14; a "Why didn't it play?" tag stood on Now Playing beside
that track before) — and a sheet with the sentence, the next step and the raw
trace; the HQPlayer screen lists the recent attempts that did not play — one
line when none failed — with every one folded under "All plays" (since
2026-11-22: a good play's trace is what a failed one is compared
against). A refused rate
combination's toast carries one action, "HQPlayer settings", which opens
that screen with the picker that needs changing (the diagnosis's `cause`:
the filter's, the modulator's). Once HQPlayer
plays that very slot — the position moving from one status to the next of
the same take, no Seek sent between them (a Seek's second is no move: since
2026-10-24), the speed keeping up — the failure is cleared and offered no
more: before, the end of an album brought back a failure from its start. The
same failure three plays in a row is the `hqplayer.failing` notice (a run
ends on HQPlayer's first answer after an `unreachable`, or on that slot
playing). API: `GET /api/player/diagnostics/hqplayer` (attempts, the failing
run, `client_errors`), `…/hqplayer/{id}` (one whole trace), `…/hqplayer/log`.
Since 2026-12-06 (B-272) the moments inside a trace (its facts' `started`,
`t0`, `closed`, a step's time) and a failed command's `ts`/`sent` are the
backend process's monotonic clock — compared with each other, never a time of
day; the attempt's own `started` (ISO) and a failed command's `at` say when.
The monotonic clock takes no step of the wall's, but it carries a VM's rate
error, which the time sync corrects on the wall alone: WSL2 after the host
slept, 4.9 % slow (measured for DLNA's position clock, which stays on the wall
for it). A span of seconds — the attempts' windows, deadlines, TTLs — is the
better for it and stays monotonic; a span of minutes held against HQPlayer's
own time is the wall clock's since 2026-12-06 (B-285 O1), as DLNA's is: an
HQPlayer 5's end with no take (two Status asks' `TrackStatus.at`), the
meter's length of an entry no status saw move (its runs' `start_at`/`last_at`
from the take's `take_at`; which runs count stays monotonic), and `build_s`.
The trade: a step of the wall inside such a span moves it by that step (1.3 s
on the lab VM), where the monotonic rate moved it by ~10 s on 200 s.

**The start, on the meter stream** (since 2026-10-22). Every attempt opens
the meter's socket for its start window — from the intent, or HQPlayer's
own advance, to its close — and the poller hands it what the stream
showed: the sessions and the runs of sound in them, frames whose spectra
are not all zero, no further apart than half a second. HQPlayer sends a
burst every 160 ms while it plays; all-zero frames are silence: a pause, a
source's digital silence, and the tail it plays out after an entry's end
while Status already says stopped; while it is stopped or builds it sends
nothing. An entry has started when a status says HQPlayer plays an entry
it names while sound runs, and the sound goes on half a second past it; or
when sound begins after the take — the attempt's first transport command
going out (`sent`, on the command's outcome), or the advance seen — after
a quiet the meter watched for half a second or more, and lasts as long
(for an advance, with no status of another take read before it). Never on
the meter alone: the entry before HQPlayer's own advance, or the one a jump
leaves, sounds on for a moment past the take while a status may already
name the next, and a socket opened then meets that sound at once. Or
HQPlayer said it played and the position moved, as before: a source's
digital silence shows on the meter as none. It moves from where the take
began — 0, or the second a Seek HQPlayer took set (since 2026-10-24): a
resume's start puts it at its second, and a Seek made while HQPlayer
builds moves it with no audio leaving, so neither is a start, and a resume
that never sounds is no `played`. A position that has not moved
judges nothing where the meter heard the start: a start whose position
stays at 0 for seconds while the meter shows sound is still started; an
attempt whose sound runs on unnamed is still starting at the window's end
or an advance's deadline, up to the minute a start is given; and a short
entry whose end its Status never shows is played: where its position
stays at 0, its sound from its first after the take that ran its length
(less two seconds) is its end, not HQPlayer giving up; a position that
moves judges the end itself. The entry a jump leaves, sounding on for a
moment past the take, and a build or a tail before the entry's first
sound are none of it, and a status of that entry read before the new
one's first sound moves no position — nor is one on the take
before the jump a start of the new one (since 2026-12-26; HQPlayer 5 names no
take). So the window lasts to the
attempt's close: the meter sees an
end its Status may not show. A start window does not ask a port that
refused at this attach again (HQPlayer's return or the next attach does),
and one made after its backend let go holds no later attachment's socket.

**The position on the clock** (since 2026-10-23). With the meter stream
closed, a filter whose start takes seconds keeps Status's position standing
still until about a second past the output delay HQPlayer reports, counted
from the take's start — from the start itself, or from the meter's close
when a start window held it open: Now Playing stopped and then jumped, and
an entry that ended inside that stretch was a listen recorded short of its
end. So once the meter heard a
take's start, the position the poller hands on — the one Now Playing shows
and the play tracker records (`max_position`: the percent listened, a skip,
the scrobble) — runs on the clock inside that stretch while Status's
stands still: from 0, or from the second of the Seek this node's start
sent (a resume); held while HQPlayer pauses, where the last tick that found
it playing read it; set by every Status position that moved — Status's
takes over as soon as it moves — and by a Seek of the person's HQPlayer
took. The stretch ends the longest output delay Status gave for the take
(3.5 s while it gave none) and two seconds past the start heard: a
position that stands still after it is a stall, never a listen, and the
clock runs no further. Never less than Status's, nor past the entry's
length. One take of one entry, its `track_serial` and URI — on HQPlayer 5,
which names none, the same entry's position back at the start is another —
and a stop ends it. A Seek counts for the take it was sent in, from the
tick asked after it: a start's own for the take that start makes, at the
entry it selected — never one HQPlayer moved on to by itself; the person's
for the take that sounds, once a tick read it and its start was heard —
one sent before may belong to the entry before, which HQPlayer can leave
gapless before a tick reads it. Without a start the meter heard the
position is Status's, as before — but for the answers in transit below.

**The answers in transit** (since 2026-10-31). HQPlayer's first answers
after its own Next or Previous name the next entry's URI and take
(`track_serial` one more) while their track index, position and length are
still the entry before's, running on (Desktop 6, read every 0.25 s: one or
two answers within a quarter second). Read as the next entry's, the track
moved to was shown at the second the one left was at and the play tracker
credited it with that second — a listen written as heard and a Last.fm
scrobble a second after the Next. Such an answer — another take and URI
than the last answer whose reading was its own entry's, with that answer's
track index and length, a position running on from its or from the
person's Seek sent through the node since — hands on the entry moved to at
0, its length the queue's until HQPlayer gives its own; the next answer that
moves the index is the entry's own. A start's own Seek sent since (a resume)
makes a take of the entry it selected, never one in transit. Answers run on
for two seconds at most from the first, and that is said when it trips; a
scrub in HQPlayer's own window right before a Next is read as it stands.
HQPlayer 5, which names no take, is read as it stands.

HQPlayer's own advance is an attempt too (`advance`, since 2026-10-18).
Onto an entry of another rate HQPlayer stops on no entry at the end of the
one before — `track` 0, its `track_serial` one more (Desktop 6.2.4: one more
at each Play, a refused one included, and at each Next of its own, the
playlist's end too) — plays out its tail, then builds the next entry or
refuses it, and Status shows neither. So the attempt opens at that first
stopped tick when the tick before played an entry of ours in its last
seconds with one after it that the node gave — read off HQPlayer's playlist
at that tick (since 2026-11-11: an entry another controller put behind ours,
or a playlist cleared since, is no advance of ours but a takeover; the
attempt opened for it was judged on that controller's playlist, "HQPlayer
refused the file", at a listening check) — no intent of ours
watched and no mutation or play
press running, and is judged at its deadline: the first stopped tick + 2 ×
the last playing tick's `output_delay` + 11 s — the tail measured up to
1.71 × the delay (an output delay of 3.05 s: decided at +5.2 s, playing at
+6.2 s), the 11 s the longest build measured (a heavy SDM filter changed
mid-play, ten seconds); with no delay reported, 3.5 s, and the trace says
so. On this machine HQPlayer's log is followed meanwhile, and its refusal
line closes the attempt at once as `rate_refused`. The close at the first
stopped tick stays a Play's. An advance that played, or one another action
took over — a takeover among them: HQPlayer read playing or pausing an entry
the node never gave while the attempt waits, or at rest on a playlist that
holds none the node gave, the take moved past the advance's, ends it as
superseded,
never judged on that playlist, and leaves the spot at the advance's entry
(since 2026-11-11) — is not kept; a start on the same take after the deadline (the
same `track_serial`) makes it `played` and clears its failure — a Play of
that entry is another take, an attempt of its own.

**A start under way** (since 2026-10-24). HQPlayer may answer the command
that starts an entry at once and build its filter before any sound leaves,
its control port answering meanwhile — no build of ours to say, and the
entry sat at 0:00 until the sound came. So every status the HQPlayer output
gives carries `starting` while the attempt watched — a play intent of this
node's, or HQPlayer's own advance — has not started by the rule above,
nothing ended it, and HQPlayer, as its latest status read it, neither pauses
(a Pause from its own window holds no start) nor stopped a start it took —
refused it, or a Stop from its own window or another controller; a stop with
its take not yet taken is its build, above, and one between the entry it
played as the start was sent and the next — its serial moved, nothing of the
take played yet — that entry's tail and the next one's build, as on its own
advance; a Stop of the start's own sequence (a new queue's, a play press's),
or a status it read there (a DSP change's resume), says HQPlayer played
nothing by then. A play press or a queue mutation holding the person's words
says it by the start it will send, where it names one: a Pause or a Stop it
holds, or a newer word that superseded its start, leaves none. It is worked
out as each status is said, never kept with the status it rides on — a
silence says the last status again, and the start may have ended since — so
it ends with the start and with every other end of the attempt: its verdict,
a Pause or a Stop, another intent, a DSP change once the start went (as
HQPlayer answers it),
the output switched, HQPlayer gone (said again as soon as the attempt closes
on a read HQPlayer did not answer, never only at the five misses that say it
disconnected). A queue edit while HQPlayer is stopped keeps it on the
stopped status the node says for the queue, until the next status says
whether it still holds. Where HQPlayer, between two entries, names none
while the start is under way — stopped on no entry, as through its own
advance across a build — the status says the start's own slot: `loading`
there, its track and the second it starts at (since 2026-12-18, B-478). A
page that read that stop drew the queue's first slot for a moment, and the
media proxy's lane read the slot the listen had left as the one to fetch.

Now Playing and the mini player spin their transport button meanwhile, as
for a renderer's `loading`, and it takes no tap or click. Behind it the
backend guards the start too: a Play — a second phone's, the assistant's —
or a tap of the track whose start is under way sends HQPlayer nothing and is
answered as that start: a second Play, or the entry selected again, would
make HQPlayer take it again and build it anew. The track is the queue slot
the start is for (a track queued twice is two) and the second it starts at
(a Seek made meanwhile moves it): the slot and second this node chose; the
entry a Play from a stop starts, where the last status names the one
HQPlayer rests on (none named, none known); the one HQPlayer's own Next or
Previous moves to, from the entry the start under way is for, else from the
place of a track the queue let go playing out, else, on the whole mirror, from
what the last status named; or the one its own advance moves on to (out of
such a removal, the slot after its place) — from 0. So a tap, always from 0,
of a track resuming at 1:30 is another start, and goes. Every word is
decided as its turn on the command lock comes — taps, Plays, Next and
Previous are watched from there — so a Play, or a tap of its track, that
waited behind a start is that start, and one that waited behind a Pause, a
Stop or another track goes as the newest word it is; a word a queue mutation
held is decided as it is carried out once the queue stands. A Play holds its
number, taken as it was asked, only once it goes: one that is the start
under way drops no start owed and not yet sent. A start a play press or a
queue mutation holds is a Play's only where a newer word made it; one an
older word made yields to the Play, as to any newer word. A word that is a
play press waits for no turn and is decided as it is asked — unless a word
that would change what starts (a tap, Next, Previous, a Pause, a Stop, a
Seek) still waits its turn on the lock: then it is a press, after that word.
Next, Previous, another track, a Pause and a Stop are newer words and go as
ever; while a play press runs, its newest word decides what starts.

The rate check reads the adaptive output rate of an HQPlayer on this machine
from its `settings.xml`: the three-state box is two values of `<engine>`,
`adaptive_rate` and `auto_family` — `"0"`/`"0"` not checked, `"1"`/`"0"`
grayed, `"1"`/`"1"` checked (Desktop 6.2.4, observed 2026-10-18) — named as
the manual names them. Grayed or checked, HQPlayer picks the rate as it plays
(grayed took 705.6 kHz for a 44.1 kHz track under a 768 kHz default and a 2^x
filter), so the fixed rate's rule says nothing; another pair, or an HQPlayer
elsewhere, reads as not known.

Since 2026-12-05 the check also says where HQPlayer picking the rate itself
finds none (its log: "No suitable output rate for 48000, stop"). Up to the
chosen rate — the ceiling — the rates of HQPlayer's list the filter's class
reaches and the modulator was not refused at are its candidates: those of
the source's family alone when checked, any when grayed or not known; a rate
under the source takes unless an "up" filter was measured to stop there.
None left, the check names the first of three causes that holds: the list
holds no rate of the family (in SDM for 48k sources: "48k DSD" off for the
output, read from the list), the family's rate is above the ceiling (that
rate named, the fix), or the modulator was refused at every rate of the
family under it. A 44.1k or 48k source alone: which family HQPlayer takes
32 kHz to is not measured. Not known, it is judged as grayed and hedged ("If
HQPlayer picks the output rate itself…"). HQPlayer's no-rate line, read at a
stop, lets these causes speak alone; where the check names none of them, the
line speaks alone. The rate lists are asked again at the check's next event
once HQPlayer here saved its `settings.xml` anew.

A stop with the adaptive output rate not known and no line read — HQPlayer
on another machine, whose settings and log the node does not read — is
judged since 2026-12-15 (B-465) by both rules (`hqp_rate_check.stopped`):
the fixed rate's, and the adaptive rule as checked, the narrower state,
which finds no rate wherever grayed finds none. Its words say what the rates
show — the fixed rate's finding, else that the chosen rate is of another
family than the track's — and the adaptive rule's finding under its "if",
then both ways out: if HQPlayer picks the rate itself, that finding's fix,
else the highest rate of the track's family HQPlayer lists above the chosen
one (Desktop 6.4.2, adaptive output rate checked: a 48 kHz stream stopped
under 45.1584 MHz, "No suitable output rate for 48000", and played under
49.152 MHz); if it does not, the fixed rate's fix (for a class's refusal a
filter described as Any — never the adaptive output rate turned on, which
at the chosen rate is the stop the first "if" names), or HQPlayer's log
where nothing at the fixed rate explains the stop. Such a
verdict is never "a decoding problem". With the state not known and a line
of HQPlayer's read that is not its "No suitable output rate" (Embedded's
web log), the adaptive rule is not said as a fact: the fixed rate's finding,
or the line, speaks. A provider's stream has no file row: its rate is the
one its bytes declare to HQPlayer (`MediaProxy.source_rate`, a FLAC's
STREAMINFO), read for the verdict when HQPlayer named none.

Since 2026-10-21 the check also says what Sautium measured of HQPlayer's
"up" on engine 6.2.4 (Desktop, PCM mode, each filter in both slots, the
adaptive output rate off, 2026-10-19), on an HQPlayer of that major alone,
naming the engine. **Measured:** of the four filters described "up" that
were tried, closed-form, sinc-medium and poly-sinc-ext2-short played 1:1 and
upward and were stopped in every downward cell — 88.2 → 44.1 kHz, 352.8 →
176.4 kHz, and DSD64 → 88.2 kHz, the DSD track converted to 176.4 kHz first;
×½ was the one downward ratio tried — while sinc-M converted downward and
was never stopped. FFT and FIR, without "up", were refused at 1:1 (44.1,
88.2 and 352.8 kHz) and played every downward cell, as poly-sinc-ext2 did.
**The rule** (since 2026-10-22, "will stop" only of a filter measured
stopping): under the source's rate, at any downward ratio, the three
HQPlayer stopped will stop, and a filter described "up" that was not tried
may stop — "may not play" in the notice's title when such filters are all it
names, and its attempt judged at the window, not at HQPlayer's first stop.
While the take of the slot a "may" names starts — under a second past where
its first status read it (a start at a spot, as a resume after a rebuild is,
reads the spot at once; a Seek sent after that status was asked — a resume's
own, one while HQPlayer builds — starts the take anew at the status after
it; and a filter HQPlayer builds and then refuses shows one playing status) — what the tick before served for that queue and setting
stands, and none is served otherwise — as on any tick whose slot is not yet
the one the check was judged for (a skip, a row tapped), and on one that
gives no verdict (HQPlayer opening an entry, a queue edit in flight on an
HQPlayer whose Status names no URI; since 2026-11-09 — withdrawn there, the
notice came back at the next tick: two wakes, no toast); past it the take
plays, and the notice leaves its rate out, heard or not (a stop is the
verdict's). A "may" HQPlayer disproves by playing — that take, HQPlayer's
own Status naming that source rate, the output rate checked and the filter
the "may" names, with the DSP keeping up — is said no more at that setting
and engine while HQPlayer stays attached, on the screen, in the notice and
by the assistant. A later measurement moves a name from "may" to "will".
sinc-M gets the class's words and its one measured conversion (352.8 → 176.4
kHz) without a stop — where the check's lines are said (the HQPlayer screen,
the assistant), for a source of its family only, never as a notice or a
verdict; across the families nothing is said of it. sinc-Mx, never tried
downward, is, since 2026-10-23, an "up" filter not tried: the atlas compared
it with sinc-M only into 705.6 and 768 kHz, and until then it was said with
sinc-M's conversion, as its twin. The 1:1 is said of FFT and FIR by name,
the other 2^x and Int filters not having been tried there. HQPlayer refuses
in two ways:
"Requested filter not possible with this rate combination A/B, stop" before
its engine starts, and, from a filter it built first (sinc-medium), one
playing status at 0 s, then "clHQPlayerEngine::Execute(): lInRate >
lOutRate" — a log cause of the same kind since 2026-10-21, and an advance
closed on it is judged by it even when that playing status came last. A
refused rate is a play's: where the first cause read after the close from
the file's add on is one, the newest refusal from there is the attempt's (a
queue handed over at once logs every add before any play) — another cause
found first still answers, as before — and an advance keeps the refusal its
follower heard since the stop, on the sheet as in the verdict. A DSD track
reaches the filter at a PCM rate HQPlayer names only in its log ("Rate:
176400, block size: …", the refused play's own; a refusal before the engine
starts names it), so before a play it is not checked, and a verdict judges
it by that rate in PCM mode, never by its DSD rate; the trace keeps whether
the source is DSD (Status `sdm` while it plays, else its file row: DSF, DFF,
or one bit a sample).

Before a play the check speaks on the HQPlayer screen (since 2026-10-18):
`GET /api/hqplayer/state?dsp=1` carries `rate_check`, `{"filter": […],
"modulator": […], "rate": […]}` (the adaptive output rate's, under the
output rate's row, since 2026-12-05) — its phrases under the row each names — for the queue
from the slot HQPlayer reads (the first while nothing has played) to the
end, judged on that read's State and lists; there the node's own atlas copy
speaks too, the screen being the node's own. The key is absent with nothing
to say, while HQPlayer is not the output, and while another controller's
playlist plays (an entry not ours, a mirror that drifted). The screen draws
the phrases in the limiter line's colour, the filter's after its facts, the
modulator's under its row. While a track of such a queue that can play plays
or is paused, the same is said as the notice `hqplayer.rate_check`, its
toast once per onset in a tab — the onset new whenever the HQPlayer backend
serves the notice for a queue and setting other than the last it served it
for, or (since 2026-10-22) a "cannot play" while the onset is a "may not
play" one — once for them — and the same while it serves it for that one, a
gap included. The setting is the mode, the output rate, both filters (an
unset 1x slot counts as the Nx filter, which then runs every source), the
adaptive output rate and, in SDM, the modulator (a PCM dither is not part of
it), so a setting left and returned to keeps the onset unless the notice was
served in between, and HQPlayer attached anew as the output (any attach,
such as a switch back to it, another HQPlayer picked, a benchmark run's end,
a play after one that found it offline or a restart of the node) takes a new
one. The notice is served only while such a track plays or is paused, as the
poller last judged it (an HQPlayer that stops answering leaves it as it
was), and since 2026-10-19 the tab remembers the onsets it has met: one
toasts the first time the tab meets it, however old, unless that is in the
connect-time snapshot, which paints it only; so neither a gap (an advance's
tail, a Stop) nor, while sessionStorage keeps them, a reload toasts one
again. Why? is on the toast and, since 2026-10-21, on the notice's row on
Network (Sync & P2P until 2026-12-08), opening the HQPlayer screen, whose line says it in place; the
row names the reason in its own text too. The HQPlayer backend holds the
check, judged again on the poller's tick after an event — a queue change, a
DSP change of this node's, HQPlayer coming back, the attach, the slot read
moving, a sampled State that differs — reading State for a new queue, a DSP
change, a return, the attach or a park's first play (below) and the lists
when none are held, the mode moved or HQPlayer came back, begun never while
a mutation or a play press runs nor before a watched intent's first
transport command — checked once, before its questions go one at a time, so
what begins meanwhile has the rest pass between its commands. A list
HQPlayer refuses (no output device) parks the check: it is asked again only
after an event that can change the answer — HQPlayer back, a DSP change of
this node's, the mode moving as sampled while HQPlayer plays, or the first
status asked for since the park in which HQPlayer plays a slot of ours, its
output answering then (once a park) — while a question left unanswered or a
build asks again on the next tick; the park and its end are logged once each
(since 2026-10-19). A started track that cannot play speaks through its
verdict alone; a "may" HQPlayer disproved by playing is said no more at that
setting (since 2026-10-22).

**HQPlayer's own log** is read on demand — the Diagnostics screen, an
attempt that ends `not_played` / `unknown` / `rate_refused` / `rejected`
without HQPlayer's words, a support warrant — and followed only while an
advance attempt waits for its deadline, from the offset at its first stopped
tick, on this machine only: opened once per attempt by a thread of its own,
each status tick reads what was appended, and a log gone, cut or unreadable
leaves the attempt to its deadline with one line in Sautium's log; while an
earlier attempt's reader still hangs (an open on a mount that dropped), a
newer one starts none and has its deadline alone, as its trace says. A refused
rate combination it names judges a `not_played`, `unknown` or
`rate_refused` attempt again, in place: `rate_refused`, the line quoted. A verdict reads the
atlas only as the site published it — the shipped file, and of it only an
entry whose release has a date: a trace and the log travel in a support
warrant, and neither the node's own copy nor a file put at the shipped path
before its release may. The log line of a `rate_refused` verdict says the
cause's kind alone; it and the line of every start that never sounded
through a fault (`not_played`, `rejected`, `no_fetch`, `proxy_error`,
`unreachable`) are warnings (since 2026-12-15, B-465). Lines read `<mark> YYYY/MM/DD
HH:MM:SS <text>` on Desktop and Embedded alike, in HQPlayer's LOCAL time (the
Pi logs UTC, the Desktop here local time, the Docker node runs UTC), so an
attempt's lines are found by its URI, never by time — the cause is read from
its own add onward, and when no line names it, the newest cause in the tail
answers. Where it lives:

- **HQPlayer Desktop, Windows**: `%LOCALAPPDATA%\HQPlayer\HQPlayer6Desktop.log`
  (Desktop 6) and `HQPlayer5Desktop.log` (Desktop 5) side by side, named by
  the major version, beside `settings.xml`, whose `<log enabled="1"/>` turns it
  on (on by default on the maintainer's machine; hundreds of MB, so it is read
  backwards to the last 200 meaningful lines — the NAA discovery heartbeat,
  `clUPnP::OnRequest()` and startup listings are dropped).
- **HQPlayer Desktop, macOS**: data in `~/.hqplayer/`; with logging on the log
  is `HQPlayer6Desktop.log` beside `settings.xml` (Desktop 6, the test Mac,
  2026-10-18).
- **HQPlayer Desktop, Linux**: the same — `~/.hqplayer/HQPlayer6Desktop.log`
  beside `settings.xml`, off on a first start (`<log enabled="0"/>`) until
  logging is turned on in its settings (Desktop 6.2.1 on Raspberry Pi OS
  trixie, 2026-11-24).
- **HQPlayer Embedded / HQPlayer OS**: `GET http://<box>:8088/log` — plain
  text, the whole log since hqplayerd started, **no login** (verified
  2026-10-02 on HQPlayer OS, Embedded 6.1.0 / engine 6.2.3; the other admin
  pages answer HTTP Digest).
- **HQPlayer Desktop on another computer**: no source from here; the sheet
  says where its log lives (`%LOCALAPPDATA%\HQPlayer\` on Windows,
  `~/.hqplayer/` on Linux and macOS, named by the major version).

A Docker node reads the Desktop's folder through a read-only mount
(`HQPLAYER_DATA_DIR` in `.env` — `%LOCALAPPDATA%\HQPlayer` on a Windows host,
`~/.hqplayer` on a Linux or macOS one — → `/hqplayer`; only `settings.xml` and
`HQPlayer*Desktop.log` are opened; the Linux console setup writes the line
where the person running it has a `~/.hqplayer`, and leaves a line of
.env's own alone, since 2026-11-30); the launcher reads its platform's own
place. Recognised causes — every pattern seen in the maintainer's Desktop 5/6
and Embedded logs, anything else shown raw: a file not found
(`AddURI(…): … CreateFile(): The system cannot find the path specified`), the
proxy's 404 (`AddURI(…): …GetHead(): 404`, `404 for range request`), a stream
type refused (`unknown mime type`), the media server unreachable
(`GetHead(): … socket error`), an empty playlist (`Empty transport`), the
device busy or missing (`snd_pcm_open()`, `ASIOInit()`), the NAA lost, a
rate combination refused (`Requested filter not possible with this rate
combination`, which names neither the filter nor the modulator), an output accepting no format
(`StartAudioClient(): no formats available`), a decode failure, a file that
would not open (`SetTransport(): failed`). `ReadFLACErrorCB(): lost sync`
alone is a transient of FLAC over HTTP, not a cause. No licence or trial line
appears in either installation's logs.

Traces and logs are content (paths, track identities): whole through the
local API, and in a support warrant only under the `playback` scope, asked
for by name, with every path cut to its last two components (drive, UNC and
any absolute POSIX path alike) and every media-proxy token to its first six
characters — a token is the capability that serves the file. Since
2026-11-03 a folder leaves as `[path]`, a trace names its track by its ids,
format and length — never its title, artist or album, even in a warrant the
person answers —, and the support scrubber cuts a library file's name to its
extension (`desktop/p2p/diag_protocol.scrub_personal`).

### Output events — what another app did to the output (2026-11-11)

Another app that also controls the output — Roon on the same HQPlayer, or
past UPnP on the same renderer — may take it, stop it, have its own track
refused, or pause the renderer. The person learns it wherever they are in
the Web UI, from a toast in the form of the output-unavailable one (decided
at the Roon coexistence listening check, 2026-11-11; before, a line and a row on
Now Playing alone, which went unseen). Now Playing keeps the state in one
line, the action first.

The backend mints an event once, where it reaches its verdict, and says it on
the status as `output_event` — `{id, kind, attempt?, reason?, cause?}` — while the
state it led to stands, so a page that missed a coalesced status still meets
it. One event rides the status at a time, the newest in kind (a refusal over
a stop over a takeover); an older one comes back when the newer one's state
ends, and any of them leaves a status that says something else (a start
waiting for its stream, an outage) and returns:

| `kind` | minted when | on the status while |
|---|---|---|
| `took` | a takeover leaves a spot: it cut the node's listen, took the output from a start that waited for its stream or from HQPlayer's own advance under way, or took it once our track had played out with a slot after it | a spot stands and the output has read no entry of ours since (HQPlayer); another controller holds the renderer at that spot (DLNA) |
| `stopped` | a take-back's attempt closes as `other_stopped` | the status offers that diagnosis |
| `refused` | HQPlayer's log names why it refused the other app's track (one event per refused track; `reason` the node's sentence, `cause` the setting it names — `filter` or `rate`) | that refusal stands (HQPlayer stopped on that playlist, the spot standing) |
| `paused` | a renderer reads paused on our track by no word of the node's | until a status that no longer says `paused_on_device` |

Every id comes from one generator (`playback.base.new_id`: the clock's
milliseconds, never the same twice in a process, a later one larger) at the
moment of the verdict — `refused` is its attempt's id, made then; `stopped`
has an id of its own beside its attempt's, which is as old as the press.
Another app playing through an output the node was not playing on left no
spot and is no event: nothing of the person's was taken, and Now Playing
offers Play (it takes the output back). The manager's own stopped status
after a queue edit carries an attached output's words on — the event, a
diagnosis, `resume`, `building`, `not_answering`, `rebuilding`: a page ends a
toast with the status that says its condition no more. A verdict made
after its pass said the status — an attempt's close — wakes the poller, so
its diagnosis and the `stopped` event ride a status at once, not a poll's
interval later (since 2026-11-14).

One toast per event and page (`app-shell.js`, `onOutputEvent`): a page tells
an id it has not met, once — a poll, a second read of the state and the next
status carry the same id — and only an event minted during its connection.
The status a connection of `/api/events` opens with carries `event_floor`, an
id from the same generator: an event at or under it happened before the
connection, whether that status carries it or a later one brings it back. So
a page opened after the event, a reload and a stream that reconnects (a phone
tab back from the background) see the player at its spot and no message;
`player.js` hands the floor on to the status the page really paints when a
newer one supersedes the connect-time one. The toast is a lasting one (since
2026-11-14): it stays until its close or until a status says the event no
more — the node's own Play among them — and a toast the person closed is not
raised again by the statuses that still carry the event; a takeover the page
told stands in the toast again once a refusal over it ended. Its Why? opens the
attempt's sheet (`stopped`, `refused`), or a sheet of the same shell with the
node's two sentences (`took`, `paused`); a `refused` that names a setting
carries one action after it, "HQPlayer settings", which opens the picker
that needs changing; the generic diagnosis toast stands down for those two
codes. Now Playing carries no word of any of it (until 2026-11-14 it kept a
line and a Why button).

### DSP load — what this HQPlayer keeps up with (2026-10-02)

Whether a filter or a modulator keeps up depends on the HQPlayer host — the CPU
build, CUDA offload (filters can run on the GPU, modulators never do), memory,
cooling — so Sautium measures it instead of predicting it
(`backend/playback/hqp_load.py`, `hqp_benchmark.py`):

- **process_speed: observed** on Desktop 6.2.3 (a laptop with full CUDA
  offload to its GPU) playing a 44.1 kHz FLAC at DSD256 with poly-sinc-gauss-xla and
  ASDM7ECv3: 2.50–2.64 from one second to the next (±3 % of jitter on a steady
  setting), `output_fill` 0.99–1.0, `input_fill` -1. What it means at the
  boundary is measured per host: the benchmark records the speed at which a
  point dropped out.
- **The build is the key.** `<GetInfo version="6"/>` is the product generation,
  `engine="6.2.3"` the build — filter names and costs hold for a build (5.15
  renamed poly-sinc-ext3, 6.1 added AHMxEC4B). Every answered GetInfo keeps
  version, engine and platform on the `hqp_endpoints` row, and for an HQPlayer
  on this machine the machine (CPU, threads, GPU, RAM as this node sees them)
  and the CUDA offload from its `settings.xml`, whose `<engine cuda>` keeps
  the three-state box: `"1"` fully checked (filters and convolution,
  observed 2026-10-02), the word `"convolution"` grayed (convolution only,
  2026-10-03), `"0"` clear; a value not seen yet reads as not known. For an
  HQPlayer elsewhere the owner says it once on the HQPlayer screen.
- **Listens leave samples** (the status poller): HQPlayer playing a slot of
  ours (never while another controller drives it), its speed and the source
  reported, 15 s into the track and 15 s past the last change of the setting
  or the source — a matrix profile or convolution switched under the same
  `<Status/>`, seen in the `<State/>` read with the sample, counts as one;
  then on every change, or once a minute. A sample is keyed by
  what HQPlayer reports it RUNS — `active_mode`, `active_rate`,
  `active_filter` (the 1x or Nx one the source needs), `active_shaper` — with
  the build, CUDA, matrix profile, convolution and the source's rate and
  channels: each changes the cost. Samples live 90 days (pruned at most once
  a day by the writer); `hqp_dsp_speed` is the per-key rollup (`n`, p10,
  median), refreshed in the same transaction from the key's newest benchmark
  point and every listen after it.
- **Headroom** on the HQPlayer screen: `GET /api/hqplayer/state?dsp=1` (the
  screen's own read; the More drawer and the Output picker's dot ask the plain
  state, a connection check) carries `headroom` — every filter at the current modulator and rate, every modulator
  at the current filter and rate, every rate at the current filter and
  modulator, for the source the owner hears (the one playing, else the file the
  queue plays next) — and each measured picker entry carries a dot and its
  speed: ok from 1.25×, tight from 1.0×, no under it. The boundaries are the
  host's own once a benchmark point dropped out there: "no" starts just above
  the fastest speed one dropped out at — every key of that build and mode
  whose newest benchmark point dropped out within 90 days, however its run
  ended (a run a trial-mode Embedded cut short at the half hour included),
  at the speed that point itself showed, never the key's p10 that later
  listens move. A key measured again without a dropout no longer counts.
  Nothing is blocked; an entry never measured has no mark and, since
  2026-11-17, the muted line "Speed not tested on this computer" (so worded
  since 2026-11-22) on its row of
  the filter and modulator sheets (a PCM dither's plain picker says
  nothing) — said only where the marks are read for a known source and
  setting (`headroom.setting`). A key a benchmark asked for that HQPlayer
  refused, never got going, or stopped answering in here (its newest answer,
  `headroom.refused`) says "HQPlayer refuses it at this setting", "HQPlayer
  never got it going on this computer" or "Over 1 min to start here" instead,
  with nothing to run — choosing a filter that stopped HQPlayer asks first
  (since 2026-11-22) — (a point is keyed by the
  rate it asked — 0 at the automatic rate slot — a mark by the rate that
  plays; both are read). A rung a neighbour on its ladder answered for
  (`implied`) carries its class in a word ("too slow", "keeps up") and the
  rate that answered, no speed — while that neighbour's newest benchmark
  answer still says so at today's line; planning never reads those rows (it
  asks the measurements afresh). Where the readings swung, the mark is their
  range ("21–33×"); "~" is left for a point near the line that did not
  settle. Beside a key the running engine has not measured, the newest
  earlier engine's mark in the same CUDA state and mode is a hint
  ("6.2.3: 2.1×", no class colour, `headroom.earlier`) — never a class:
  Compare by ear, the rate check and the benchmark's plan read the running
  engine's alone (the owner's word, 2026-11-22). Where a run can play the
  source as a test signal — PCM stereo at a rate of the 44.1k, 48k or 32k
  families up to 768 kHz, `headroom.measurable` — and a run could start, the
  line ends in **Test speed** ("Measure" until 2026-11-22):
  the benchmark for that entry alone (`POST /api/hqplayer/benchmark` with
  `{"entry": {"kind": "filter"|"shaper", "name", "src_rate",
  "src_channels"}}`, the source the state's `headroom.source` named; in the
  mode HQPlayer is in). Its points (`hqp_benchmark.entry_grid`): the owner's
  own setting — every run's control — then the entry with the rest of the
  owner's setting, at the owner's rate, the one key the row's mark reads; no
  ladder, no drift check, asked even when an earlier answer covers it. The
  hold, the lowered volume, the put-back and the ledger are every run's.
- **The benchmark** (`POST /api/hqplayer/benchmark`, `GET` for its state and
  the results, `…/cancel`): one mode — the one HQPlayer is in; the other only
  when asked (`{"mode": "pcm"}`) — and only the points nothing covers yet:
  within 90 days a benchmark sample or three listens of the key, or an
  earlier run's point that ASKED for it and ended in an answer
  (`hqp_benchmark_points`: measured, unsettled, dropped out); for as long as
  the engine build is the same (since 2026-11-25: a build
  that took past the limit does not get faster with time, and a refusal is
  the engine's own rule) one HQPlayer refused, never started on this host,
  or did not start within the build limit (`slow_start`, since 2026-11-22;
  migration 072 named the two silent builds of 2026-11-20 so) — not one that
  failed to run, nor a rung a neighbour on its ladder answered for
  (`implied`: written for the sheet, read afresh by every plan)). A repeat run fills gaps: a combination HQPlayer refuses
  ("…512+fs" below 512×) and an adaptive output rate that plays another rate
  than the one asked are never samples of the asked key, and the ledger is
  what keeps them from being planned again. HQPlayer refuses a combination at
  the Set* command, or at Play: it stops at once ("Requested filter not
  possible with this rate combination 44100/49152000, stop" — sinc-MGa asked
  to take a 44.1 kHz source to 48k × 1024, 2026-10-03). A point stopped again
  after its one re-Play, its position never having moved, is refused in
  seconds, not waited out — the first run on that HQPlayer waited 60 s each
  and gave up after three — once a setting that started earlier in the run
  starts again: an output that went away stops every Play the same way, and
  then the run ends with nothing marked refused. A cancel wakes whatever the
  run waits on, a silent build included; putting HQPlayer back waits 5 s an
  answer and leaves a still-silent HQPlayer to the recovery, never resending.
  SDM: every modulator across the DSD rates with the owner's filter, every
  filter at the owner's rate with the owner's modulator — once the owner's
  own setting keeps up there: with one that does not, every filter measures
  the modulator (on a Pi 5, ASDM7EC-ul at DSD128 ran 0.26–0.30× under four
  filters from halfband to long-ip-2s), so the filters wait for a setting
  that does and the run says so; PCM: every filter across the rates, from
  44.1 and 96 kHz sources. A source
  plays at the rates of its own family — a whole power of two away, 44.1 kHz:
  88.2 kHz … 44.1k × 1024 — and at the owner's rate: another family takes an
  asynchronous conversion some filters refuse. A PCM source is never asked
  under its own rate: the benchmark measures upsampling. (On 2026-10-03
  Embedded 6.2.3 stopped a 96 kHz source at 48 kHz with
  "clHQPlayerEngine::Execute(): lInRate > lOutRate", then reset itself and
  played another entry; the filter was not recorded.) A DSD source goes down
  to PCM rates, its conversion. Each modulator (PCM: filter)
  on a source is a ladder over its family's rates (the owner's word, 2026-10-03): it
  starts at DSD256 (PCM: 8×, 352.8 or 384 kHz), climbs while the setting
  keeps up — at the host's "ok" boundary or above, no dropout — and goes
  under its start only while the rate above does not (a start HQPlayer
  refuses leaves it to the rungs above), that rung measured
  next, before anything else: a weak host shows what it does run first. A setting's speed falls as the rate rises (every ladder on a laptop:
  ASDM7ECv2 5.47× → 2.79× → 2.11× → 1.09× → 0.64× from 64× to 1024×), so a
  rate a neighbour answers for — above one that is tight or too slow, below
  one that keeps up — is never measured, during a run or by a later one. A
  refusal says nothing about speed and stops no climb: HQPlayer refuses the
  AHM modulators from 64× to 512× and runs them at 1024×. The owner's own
  setting goes first and last (the thermal drift check) — since 2026-12-08
  (AB-3) from the 48 kHz signal at a fixed rate of the 48 kHz family, a
  conversion within the family (from the 44.1 kHz one some filters refuse
  768 kHz, and a run then had no control; its 44.1 kHz point there is one of
  the points across rate families), from the 44.1 kHz one at that family's
  rates or Auto; a run that measured nothing opens its note with the first
  setting that did not play and HQPlayer's reason; between them the
  ladders' starts with every point of a single rate, then the steps by their
  distance from the start, down before up, each shuffled — the dropout
  boundary shows where the ladders stop. Until 2026-10-03 every modulator was measured at every rate,
  the highest first (the probe row). On Desktop 6.2.3 in
  SDM (77 filters, 36 modulators) a first run plans 149 points with four DSD
  rates of one family and 185 with the ten rates of both families an NAA
  output offers (221 and 262 before the ladders, 447 when every rate was
  measured), and asks fewer: a rung above one that does not keep up is
  passed over as the run goes. HQPlayer answering is the whole precondition
  of a start — not the backend's queue mirror: the attach may not have
  mirrored the queue (HQPlayer was not up yet), the run sets HQPlayer's
  playlist itself and the attach that takes the output back mirrors afresh;
  what holds a run back is HQPlayer playing an entry that is not in the
  queue, read off the status the start itself asks for
  (`HqpBackend.reads_foreign` — another controller). The run borrows the output
  (`PlaybackManager.hold`): it begins once a queue replace still adding
  tracks and a play intent still attaching are through, the link is lent and
  the backend detaches without a switch away — no Stop, the run stops
  HQPlayer itself; a command of that backend still on its way is refused
  from then on — every other Sautium path to HQPlayer answers 409
  (busy, not broken: the UI points at the run's Cancel, not at the Output
  picker), an output or address change included, and the queue mirrors back
  when it ends. HQPlayer goes to the bottom of its `VolumeRange` first, read
  back, when that lies below the owner's level (otherwise the owner confirms
  the amplifier is down); the signals are pink noise at about -20 dBFS,
  24-bit FLAC, 120 s, handed over as media proxy URLs — and the owner's last
  DSD file, while it is still there, only when the plan has DSD-source
  points. A point is Stop → its changed knobs → State read back (the
  selection the run set last is kept on its row) → SelectTrack, then
  `<Status/>` until it names the slot (2 s at most — a stopped HQPlayer plays
  the slot it is given; the read confirms which) → Play, only where the
  select left HQPlayer stopped on the slot (since 2026-11-22: 6.3.3 in PCM
  refuses DSD128 to any rate under the 352.8 kHz it decimates it to,
  "Requested filter not possible with this rate combination 352800/176400,
  stop", forgets the slot, and a Play then started the playlist at its first
  entry — "HQPlayer played entry 1 instead of 3" ended two runs); another
  entry playing is selected once more. Its readings count after 5 s of
  moving position (counted again when the position stalls for two ticks
  before them). Far from the class line its class is plain however they
  swing (since 2026-11-22: on 6.3.3 they swing ±5–15 %, and the ±2 % band
  had settled 21 of 507 points ever): five readings or more whose lowest is
  1.5 × the "keeps up" line or more (1.88× at the default line), or whose
  highest is under the "too slow" line over 1.5 (0.67×), decide it, its
  speed the p10 of all of them, their lowest and highest kept (`speed_lo`,
  `speed_hi`, migration 071). Near the line the readings are accepted when
  the last five stay within ±2 % of their mean with no trend (a running
  average can be equal three times and still lag), and are recorded
  unsettled at 15 s; the p10 is stored with the time to start and to
  settle. A dropout is
  the DSP falling behind and only that: once the readings run, the output
  under 0.1 for three ticks while the input holds, the position frozen for
  two, or the transport stopped, at a speed under 1.5×; before the readings
  (the buffer still filling, the average still holding the initialisation)
  the same signs count only under 1×. A tick counts only when HQPlayer
  refreshed its `<Status/>` since the last one: Desktop refreshes it every
  second, Embedded on a Pi 5 per output block — position (in steps of about
  one second of audio), speed and fills frozen together for up to 7.6 s at
  32× (engine 6.2.3, 2026-10-03). Read as a frozen position, that reset the
  count before the readings forever ("no verdict within 90 s" at every
  setting near or above real time) and failed a point at 9–32× once they ran;
  the same snapshot again is no news, and a frozen position is a refreshed
  status that did not move. An output that keeps no time — HQPlayer's ALSA
  null device, an Embedded with no DAC chosen — plays the signal out at the
  DSP's speed (120 s in five on a Pi 5 at 24×, 2026-10-04): the stable
  seconds count in audio as well as in time, and a slot played faster than
  twice real time that stops, or goes on to the next entry, ran out — its
  readings so far are the point, unsettled; three of them in a row ended
  runs as "did not play" until then. A dropout is recorded only once
  HQPlayer answers the next read: a trial-mode Embedded running out stops its
  transport and then drops every connection, and that stop is not the DSP —
  the point is made again or the run ends. Anything else that ends a point — a
  stop at a healthy speed, a stream that starved, a position that does not
  move 60 s after Play while HQPlayer answers, no verdict 90 s after Play —
  fails it, and a later run measures it again. HQPlayer answers nothing on
  its control port while it builds a setting — from the start until the
  build is done, on every connection: on a laptop (Desktop 6.2.3,
  2026-10-03) 10 to 27 s for sinc-MGa at 512× and 1024×, 56 s for
  poly-sinc-mp and 3 min 13 s for poly-sinc-long-lp at 44.1k × 256 — and
  carries out what it was sent meanwhile once it is free (Embedded does not:
  a command on a connection that closed meanwhile is dropped). Embedded on a
  Pi 5 answers all through a build instead — playing, position 0, speed 0,
  nothing out, for 15 to 70 s — and that time too is the build's, not held
  against the start (`_building`). It keeps a design
  it built: the same setting asked again starts in a second, so a slow
  first build is a start time (`init_s`), not a setting the host cannot
  run. A point starts at the SelectTrack (a stopped HQPlayer plays the slot
  it is given — "GoTo 1", then "Play (1/0)" in its log), and from there the
  run asks for `<Status/>` again on a new connection every 20 s (45 s
  until 2026-11-22) until
  HQPlayer answers, then watches the point on — the silence is not held
  against its start and point deadlines. The second live run gave up after
  10 s instead and set HQPlayer up again: its Stop arrived right after the
  build and stopped what had just been built, and a build it interrupted
  failed inside HQPlayer (`ThreadPoolCreate(): lThreadCntr != 0`, `Stop
  request (reset)`). A point still building after a minute (10 minutes
  until 2026-11-22), HQPlayer
  answering all through (Embedded), never started on this host
  (`unstarted`): not asked again by a later run, which would only take the
  machine back where the build took it (the second run met HQPlayer grown
  to 38 GB on a 32 GB laptop, swapping); its ladder steps down from it.
  Three points of one source in a row that do not play end that source's
  points, said in the run's note; the run goes on with the others and ends
  only when its control's source — the owner's setting's, the 44.1 kHz
  signal's when that plays from the 48 kHz one (since 2026-12-08) — goes, or none is
  left (since 2026-11-22; before, any three ended the run).
  Kept for good, that mark waits for a control: the first setting the run
  saw start is played again, and only if it starts (within three times its
  first start, a minute at least) is the point recorded — otherwise HQPlayer
  stopped starting anything and the run ends with nothing marked. An
  Embedded whose output engine no longer came up after its stream had fed
  it one file over and over (2026-10-03) left a light filter "never
  started"; a DAC switched off mid-run would do the same. Before anything
  in the run has started there is no control: the point failed instead,
  asked again by the next run, and three in a row end it — an engine hung
  before the run would otherwise have marked the owner's own setting, and an
  owner's setting HQPlayer stops at Play from the 44.1 kHz signal would have
  ended every run at its first point. A silence after which HQPlayer
  answers stopped is a reset or a build that stopped: the point is made
  again, never a dropout at the speed it showed last; a silence while it
  played starts the point's reading afresh, its drained output then ticks. On HQPlayer's ALSA null device the lightest
  filters (`none`, polynomial, IIR) make Embedded's stream reader cut its
  stream short, resume it, seek past its end ("416 for range request",
  `FLAC__STREAM_DECODER_SEEK_ERROR`) and stop — after which its output
  engine may not start again until HQPlayer restarts (2026-10-04): a DAC
  as its output is what the benchmark should run against. That is the
  reader's fault of "Streams go under the stream contract" above; the
  signals go under that contract since 2026-11-29, and the null device has
  not been run again since.
  Since 2026-12-11 (AB-5b) each ask of that wait is bounded by what is
  left of the limit, so the limit is the same on any link (a comparison's
  waits 45 s for an answer, where the run's own waits 20 s): on a run the
  asks end at 20, 40 and 60 s as before, but after the pauses of a
  reconnect an answer that used to be taken up to 20 s past the minute is
  now a slow start.
  An HQPlayer silent that long, from the point's Play on, did not start the
  combination here within the bound (`slow_start`, since 2026-11-22): a
  long build and a stopped HQPlayer look the same from outside — 6.3.3
  Desktop built poly-sinc-hb-xs at 44.1 → 768 kHz for 6 min in silence and
  then ran it at 21×, and between rate families some filters take hours to
  build (the two silences of 2026-11-20,
  with the CUDA resampler, were most likely builds the owner ended after about half an
  hour). The bound is a minute (the owner, 2026-11-22: a person does not
  wait minutes for the music to start, and the same filter at the same
  ratio is built again at every album of another rate; of 1 451 builds in
  the lab's HQPlayer log, every one within a rate family took ≤ 10 s, and
  between families all but four ≤ 10 s), and the run ends at it: HQPlayer
  answers nothing while it builds. At 20 s of silence the run's line says
  HQPlayer is still preparing that filter at that rate and that between
  rate families some filters take long to prepare. Restarted out of a
  silence past those 20 s, or gone past the reconnect pauses, HQPlayer did
  not come out of the build: the point is a slow start that ended
  (`build_end = 'ended'`, since 2026-11-25 — the kernel
  ending it for memory and a person's restart out of the build look alike
  from here; until then it failed and was asked again), shown as "Ended
  HQPlayer here" and never asked again on that engine; the run ends there
  and puts HQPlayer back as soon as it answers. Cancelled past them, the
  run is marked as having lost HQPlayer, so the restart that follows is
  put back whole. A run that ended at the bound reads the slow start's end
  off HQPlayer's first answer after it, before anything is put back, by
  its `<Status track_serial>` — one more at each Play, counted afresh when
  HQPlayer starts: lower than the run last read it, HQPlayer was started
  again out of the build (ended); as high or higher, it built on and
  answered — with the seconds from its Play to that answer (`build_s`, the
  sheet's "it took …"; both ends this backend process's since 2026-12-06,
  B-272 — before it, the row's `at` by the database less this process's
  `datetime.now()` — and on its wall clock, a build's minutes carrying a
  VM's monotonic rate error (B-285 O1). A connection the hop drops changes no serial;
  without one (HQPlayer 5), or with nothing ever played, the end is not
  known and stays unsaid.
  A `slow_start` point is not asked again on that engine, CUDA state and
  mode; the run ends at once and says HQPlayer is still preparing it or has
  stopped — busy cores, still working; idle, stopped; either way a restart
  ends it — and that Sautium puts everything back when it answers, and
  marks itself as having lost HQPlayer (`lost_at`): what a restart leaves —
  HQPlayer's own saved settings — is no one's change, and the run is put
  back whole over it. The points at a
  rate of another family than their source's (only the owner's rate makes
  one — a fixed rate, or Auto playing across families where HQPlayer's
  Auto rate family is off) are planned only when the owner asks for them
  (since 2026-11-25: the sheet's "Measure across rate
  families…", its question saying what they may cost and that Auto rate
  family avoids the build; `{"across": true}`): every slow build and both
  ten-minute silences were that conversion, and on a 16 GB Raspberry Pi
  (engine 6.3.3) builds of it ran past 30 minutes and one took HQPlayer's
  memory whole — 15.3 GiB, the kernel ended it. Asked, they go after every
  ladder point, before the closing drift check. The owner's own setting is
  planned whatever its family, and in SDM the filters at a fixed rate of
  the other family are measured at its twin in the source's family (the
  rate Auto rate family picks), none where HQPlayer lists no twin. The
  estimate and the run's note say how many were left out. At an automatic output
  rate the owner's setting plays first on each source, and the rest is
  planned at the rates it played (asked as Auto plays it where HQPlayer's
  list does not hold that rate), so the rows the sheet reads there are
  filled. A
  setting far below real time can take a weak host down with it: on a Pi 5,
  poly-sinc-long-lp with ASDM7EC-ul at DSD128 left HQPlayer playing it after
  a cancel, its control port answering nothing for minutes, until it was
  restarted (2026-10-03). A run does not start while Sautium still loads
  its models on the same computer (the startup pre-warm included: a run
  begun a minute after a restart measured the owner's own setting at 1.73×
  under the translation model's CPU load, 2.18× after). The run's
  connection reconnects when HQPlayer drops it (at once, then after 1, 2, 4
  and 8 s): HQPlayer may have restarted under the run, so the volume is
  lowered and read back and the signals loaded again before the point plays
  again. Everything is put back at the end, on cancel,
  on failure and when the app stops (it waits up to six seconds); a run cut
  short before that — the process died, HQPlayer stayed away or silent — is
  put back the next time HQPlayer answers, at the attach or at the poller's
  next answer, while HQPlayer still shows a mark of the run: its signals, the
  lowered volume, or the selection it set last (an HQPlayer that restarted
  keeps that, maybe nothing else) — only once HQPlayer answers, never on a
  trial-stopped box that takes a connection and drops it. A run HQPlayer
  went away under — it closed, reset or refused the connection as the
  put-back at the end tried it, the app not stopping (`lost_at`, counted
  as it happens, a silence after it included; a silence alone is no loss
  — a busy HQPlayer's run is one cut short like any other) — is put back
  whole while HQPlayer shows what a box that just booted shows: stopped,
  reading no entry of another controller's — none, a source of the run (a
  signal, the owner's DSD file it measured, known by the URI the run handed
  — `dsd_uri`, migration 038), or one this node gave it, a
  stream at its own media proxy of an earlier session included (since
  2026-10-14). What it booted
  with is no one's change; playing, pausing or reading another
  controller's entry, it shows more, and the run is judged as any run cut
  short — nothing stopped, nothing reset over another controller's
  playback. Its volume is lowered to the owner's level when HQPlayer came
  back louder, raised only from the level the run set itself, and
  otherwise left as it is; one notice (`hqplayer.run_restored`) says
  Sautium lost the connection to HQPlayer during the run of that date (after
  a hang: that HQPlayer is back and its settings are as they were) —
  the date keeps a put-back days later from reading as a change made on
  its own — and that the settings from before it were put back, with the
  level the volume was left at beside the owner's, until the owner saw it
  or a new run opened its row. The put-back is a
  DSP item of the HQPlayer's link as of the run's end (one made afresh
  owes it anew, as it does after the process restarted — an item kept in
  memory — unless a person superseded it on the link it was owed on): a
  DSP change the owner makes first, their switch to another output or to
  another HQPlayer supersedes it — written in the run's row where it
  happens, so no later answer and no restart puts it back
  (`hqp_benchmark.left_by_person`) — and so does any knob the owner set in
  HQPlayer's own window since: judged knob by knob (mode, rate, filter,
  modulator, volume) on HQPlayer's State as it answers it (a Desktop says
  nothing while it builds, an Embedded box names the selection it builds),
  one that is neither the run's last point nor what was there before the
  run is theirs, whatever the others still hold — for a run HQPlayer went
  away under, only once it shows more than what it booted with. The mode
  the run switched into, which State does not show while HQPlayer is in
  another, is judged the same way: entered and read, its selection put back
  from the run's last point or left as the owner's, then HQPlayer back in
  the mode it was found in, that mode's selection read again — but only on
  an HQPlayer at rest (stopped, reading no other controller's entry), since
  switching its mode restarts its output. Busy, the run is marked
  (`measured_unchecked_at`, migration 039) and a notice says the mode is not
  checked yet; it is judged at HQPlayer's nearest rest, or at a new run's
  start, at the rest the run's own Stop makes, whatever entry HQPlayer
  stopped on — the start is the owner's own act, and the run takes HQPlayer
  over (2026-10-15), before that run reads the owner's selection — a test
  point is never taken for theirs (since 2026-10-14). A selection goes back
  only while HQPlayer shows its mode, and one HQPlayer will not take back is
  no verdict: the mode stays unchecked, the refusal said (2026-10-15) — on a
  run of the mode HQPlayer was in too, the owner's selection there the one
  the run found (2026-10-16). Each rest tries once; HQPlayer at rest that
  does not let the mode be read (a SetMode refused or not shown, no State
  there, a selection or the way back refused, the lists of the mode it was
  found in not given) is tried again only at a new run's start
  (`measured_refused_at`, migration 040), and one that still does not
  refuses only a run that would read that mode — a run of it, or HQPlayer
  found in it — while a run of another mode goes, the mark standing
  (2026-10-15). Such a mark — a mode the output no longer offers among its
  causes, which no check gets past — the owner may leave as it is from its
  notice (since 2026-10-23): the mark, a return point still standing and
  their notices go, the run's note says whose word it was, and no rest or
  run's start tries that mode again. Before a check leaves the mode it
  found, that mode and its selection by name go on the run's row as the
  return point
  (`measured_from_*`, migration 041): the next check — a put-back's own too
  — or run start takes HQPlayer back there first, on a stopped HQPlayer, and
  only then judges — after a node restart too — and a run never reads the
  mode Sautium left HQPlayer in as the owner's: when HQPlayer does not go
  back, the run is refused. The point goes once HQPlayer is back there — the
  check's own way back, a return, or the owner's own switch, which the
  poller sees in State — or once a person's change makes HQPlayer theirs
  (2026-10-15). Neither the put-back nor a person's change waiting for the
  command lock behind it closes the run the other way: the row is closed
  while the put-back still holds the lock, and a switch away or another
  HQPlayer chosen meanwhile — accepted at once, without the lock — leaves
  the run to the put-back's own end: it went; or the switch drops its next
  request, wakes the one on its way or leaves it reading no state, and the
  run is left to the owner. Never the node's own re-attach of the same
  HQPlayer, nor a new run's hold. The run is then closed as left to the
  owner (since 2026-10-13): nothing more is put back, and the volume is
  never raised for them — save one HQPlayer still holds at the level the run
  lowered it to when a knob of theirs leaves the run to them: that level is
  the run's, and goes back to theirs (since 2026-10-14) — and one notice —
  through the notices channel and on the HQPlayer screen — names what still
  holds the run's test values, each as now → before the run (named from
  HQPlayer's lists of the mode the run measured, read in that mode — a list
  HQPlayer did not give is asked again at its next answer there), and a
  volume left at the bottom of the range for them to raise, until they
  changed it all or a new run opened its row. In another mode State shows
  that mode's selection, and HQPlayer keeps one per mode: the notice names
  the knobs the measured mode still keeps by that mode's name, as they were
  last read there, until HQPlayer is read in it again. The poller reads
  HQPlayer's State for it while it stands; a write, a read or a wake the
  database fails costs the notice — done again at a later answer — never the
  poll, and a read a close or a new run overtook is read again. The notice
  stands on the run's row, whatever the output is now: a restart or another
  output never ends it to raise it again; until the poller has read HQPlayer
  it says the test settings may still be there. A new run takes a put-back
  still owed first — at its start, and again as its first step — and reads
  what HQPlayer holds after it; the run it took is closed then with no
  notice, however it was put back or left — the new run reads HQPlayer as
  theirs — and a mode it leaves unchecked is said only once no run will
  judge it: the start refused after all, or the run over before it got there
  (2026-10-15). A run of the mode HQPlayer is in takes that mode from what
  it reads at its own rest, not from the start's read: a check of ours may
  hold HQPlayer in the other mode for a moment, or have left it there for
  the run to take it back first (2026-10-15). Forgetting the HQPlayer takes
  its measurements with it; it is refused while a run measures it. The
  estimate of a run's length takes the pace of the last run that ended or
  was cancelled (on a trial-mode Embedded the owner cancels before the half
  hour is up and runs again: a repeat run measures only the gaps). Without
  an estimate the block says why (`no_estimate`, since 2026-10-11): the
  HQPlayer is not registered yet, it did not report its state, a list a run
  is planned from is missing, or its mode follows the source.

Measurements stay on this node: in the `.sbk` backup, not in the life-data
merge (their endpoint is this node's registry), not in P2P sync.

#### HQPlayer Desktop beside Sautium on one Raspberry Pi

Cap HQPlayer's memory, so that a runaway filter build ends HQPlayer at the
cap instead of taking the whole machine. `./sautium hqplayer` makes
HQPlayer's unit with the cap and `Restart=on-failure` — 10G on a 16 GB
board, 4G on an 8 GB one, for now: a measurement of HQPlayer and the node
together sets the lasting values — and, where the kernel's memory
controller is off (Raspberry Pi OS starts with it off), prints the root step
that turns it on: `cgroup_enable=memory` at the end of the line in
`/boot/firmware/cmdline.txt`, then a reboot. A unit of your own is adopted
by its name and never changed: add `MemoryMax=`, `MemorySwapMax=0` and
`Restart=on-failure` under its `[Service]` yourself (HQPlayer builds at
Play, not at its start, so a restart does not loop). A fixed output rate
across rate families is the one setting that ran a 16 GB Pi out of memory
(engine 6.3.3, 2026-11-25: 15.3 GiB, the kernel ended HQPlayer — within a
family HQPlayer peaked at 4.6 GiB); Auto rate family avoids it.

With the controller off (Raspberry Pi OS's `cgroup_disable=memory`) a
`MemoryMax=` has no effect, and after a restart Sautium puts a Benchmark's
test setting back at HQPlayer's first answer.

**Started, stopped and set from the Web UI** (since 2026-12-01).
On a Linux node with the host agent, `./sautium hqplayer`
— run once HQPlayer Desktop's package is installed, before or after
Sautium — records the unit the node may act on: your own user unit that
runs HQPlayer is adopted by its name and never changed; with none, it makes
`sautium-hqplayer.service` (HQPlayer with Qt's `offscreen` platform,
`UMask=0077`, the memory cap by the machine's memory — 10G from 12 GiB,
4G from 6 GiB, none offered below — `Restart=on-failure`) and asks once
whether HQPlayer starts with the machine. An HQPlayer of another user or a
system service is said and left alone. The HQPlayer screen then starts,
stops and restarts it, and writes the settings its control protocol does
not reach — the output DAC (by its ALSA card's name, `hw:CARD=<id>`, which
survives the card's number moving), and since 2026-12-07 (HQP-HERE-2) one
list the agent's table and the screen share (`host_channel.HQP_ROWS`):
Adaptive rate (off, grayed, on), DAC bits (Default, 8–32: 20 for an R2R DAC
the manual names), 48k DSD, SDM pack (none, DoP), the hardware buffer time,
Short buffer (three states, named since 2026-12-08 by the author's three
FIFO lengths of 2026-10-02: Off the full one, best for music; Half, for less
delay to volume control; Minimal, for video or live sound; the manual: a
shorter buffer makes dropouts likelier. Grayed, `engine@short_buffer` = 1,
is Half and checked Minimal by HQPlayer Desktop 6's tooltip on the box
(read by the owner, 2026-12-08)), Quick pause, DSD
sources' 6 dB gain, Direct SDM, Multicore DSP, blocks per cycle, the log and
"Allow control from network" — to `~/.hqplayer/settings.xml` and
`~/.config/Signalyst/HQPlayer 5 Desktop.conf` (HQPlayer 6 keeps its Qt
settings under 5's name), HQPlayer stopped first and started again to take
them. DAC bits, 48k DSD, SDM pack and the buffer time are kept per output
backend: written on the element `engine@type` names. Each key was read from
Desktop 6.3.0's window after a write and kept by its exit (2026-12-07);
DAC correction was left for a later slice by the owner (2026-12-07). The licence is still registered
in HQPlayer's own window.

**Its start settings** (since 2026-12-07, B-305). HQPlayer starts from
`<defaults>`, so a filter set from Sautium is gone after a restart or a
reboot — and on a Pi with no screen its window is out of reach. "Use what it
plays with now" (HQPlayer's own settings, while it runs) reads State and the
lists of the mode in force (`hqp_here.start_settings`) and writes that mode
and its selection — the Nx filter, the 1x filter where HQPlayer reports that
slot set (HQPlayer 5 has none, and an unset slot leaves the file's), the
shaper or modulator, the rate when not Auto — as `start-*` keys through the
same file road; the other mode's keys stay. Refused while a benchmark or a
blind comparison holds the output: its test selection is no start. [source] is refused: which mode's lists its State points
into is not proved. HQPlayer writes its files only at its exit; the next Stop
or Restart the agent makes of a running HQPlayer says whether its exit kept
what was written since the last such check. Nothing
but this action asks for a `start-*` key: the settings route refuses them.

**Never a question on a screen nobody sees.** HQPlayer 6.3 asks, in a box on
its own screen, about Adaptive rate with SDM as the default mode and the
output's 48k DSD off ("may lead to 48k source rate family being
unplayable") — and while the box is up its engine and control port answer
nobody (seen after the window's OK, Desktop 6.3.0 on Windows, 2026-12-07; at
start, with the same file, no box there; Linux not yet read). The file road
refuses a write that makes that combination, by name, and a start that does
not answer within its 20 s is said as HQPlayer possibly waiting on a
question on its own screen.

**The DSP after a restart the node asked for** is put back and judged by
reading HQPlayer back by name (since 2026-12-07): the log says what was asked
and what HQPlayer reads right after, never only that the commands were
accepted. Five put-backs on a Pi logged "ok" while the filters came back as
the file's defaults. On Desktop 6.3.0 for Windows a filter set while stopped
held through the next Play's build; a build that put the defaults back on
the Pi would still read as put back, since the read comes before any Play —
the start settings are the road that survives a restart whatever the cause.

**A DAC unplugged while HQPlayer plays wedges it** (Desktop 6.2.1, engine
6.3.3 on ALSA, read on a Pi 2026-11-30): `ALSA output error: No such
device`, then its output engine's stop never returns — the control port
takes connections and answers nothing, and hours later its control thread
ends. Plugging the DAC back revives nothing; a restart does. The node hears
the DAC leave and return (the kernel's sound-card events), says it while
it is away, and at its return restarts an HQPlayer that does not answer.
Since 2026-12-12 (DAC-GONE-1, B-415) the notice (`hqplayer.dac_gone`, "HQPlayer's
DAC is disconnected") stands only while the saved output is the HQPlayer on
this machine, HQPlayer plays to that card, and the host's word does not
have its unit stopped (`hqp_here.dac_gone`): with the output a renderer,
the browser or another HQPlayer, Sautium plays to no DAC, and the card's
absence is the DAC row of More › This machine › HQPlayer on this machine
alone. The restart at the return is unchanged: it serves whoever plays
through HQPlayer.

### Firewall
HQPlayer's machine lets the node in on TCP 4321 (control), UDP 4321
(HQPlayer's discovery datagram — without it the picker's scan does not see
this HQPlayer, and it goes in through Add device by address) and TCP 4322
(the peak meter's stream — without it the meter says the port gives no
answer). An HQPlayer on another machine fetches its tracks from the node's
media proxy — 8830 on a Docker node, 8832 on a launcher node, whose Windows
firewall rule the launcher makes — LAN-only (CLAUDE.md, Security Posture
rule 3). The person's steps are in `HQPLAYER_QUICKSTART.md`.

## Testing

Make HQPlayer the output (More → Audio output), then use the assistant tools
against the running instance: `hqplayer_get_settings` (product, version,
engine, the DSP lists), `hqplayer_get_status` (playback state, track,
position, volume), `hqplayer_set_filter`, `hqplayer_play` /
`hqplayer_pause` — they refuse while another output is selected. `GET
/api/hqplayer/state` reports the connection state (`connected`), and so does
the HQPlayer row of the More drawer. The suite drives a fake HQPlayer, never
a live one.

## Known Limitations

### Not supported by the client (as of 2026-12-05)
- 🔒 **Authentication** - Advanced security features (ECDH + Ed25519)
- 🔒 **Encrypted Commands** - ChaCha20Poly1305 encryption for file paths
- 💾 **Playlist Load/Save** - Saved playlists management
- 🖼️ **Album Art** - Cover art retrieval
- 🔊 **Output Device Selection** and **start settings** - not in the control
  protocol. On a Linux node with the host agent the HQPlayer screen writes
  them to HQPlayer's own settings, HQPlayer stopped first (since 2026-12-01,
  the start settings since 2026-12-07, § "HQPlayer Desktop beside Sautium on
  one Raspberry Pi"); elsewhere they are chosen in HQPlayer's own window

### Workarounds
- **Authentication**: Not required for basic playback control
- **File paths**: Using unencrypted URIs works fine on local network

## Shipped since the first iteration

- ✅ Playback control, status monitoring, DSP settings (filters, shapers,
  modes, rates), matrix profiles, convolution and parametric-EQ presets.
- ✅ Queue ownership moved to Sautium: `backend/playback/` holds the
  canonical queue and mirrors it into HQPlayer's playlist, so HQPlayer is
  one output among several (DLNA, browser, local) rather than the only one.
- ✅ Natural-language control through the assistant's `hqplayer_*` MCP tools
  ("what's playing", "play something similar", filter changes).
- ✅ HQPlayer Embedded on the LAN, fed by streams from the media proxy
  (2026-09-27; under the stream contract since 2026-11-29); an HQPlayer's own library imported as album variants
  (`hqp_library.sync`, 2026-09-27) — the library is not browsed as HQPlayer's
  tree, it joins the catalogue; HQPlayers found by the network scan and
  picked in the Output picker (2026-09-28).
- ✅ The peak meter on the HQPlayer screen (2026-10-07, § "The peak meter").

## Future Enhancements

### Meters for the other outputs

The peak meter reads HQPlayer's own meter stream. The other outputs hold
their signal elsewhere: the local engine in its ring buffer (the PortAudio
callback already holds `int32` frames — a peak/RMS accumulator read from the
other side, which must not slow the RT callback), the browser in the page
(an `AnalyserNode` over a `MediaElementAudioSourceNode`; media is
same-origin, so Web Audio is allowed). DLNA has no signal to meter — the
renderer is across the network and GENA carries transport state — so it
shows no meter, by the rule that hides seek on an output that cannot seek
(POSITIONING §9). Ballistics stay rendering, applied once above whichever
source supplies the numbers.

### Other

- **HQPlayer playlist load-save** — not needed while Sautium owns the queue.

## Troubleshooting

### Connection Refused
```
HQPlayer at <windows-host-ip>:4321 unreachable since 2026-10-21 08:00:00: connect to <windows-host-ip>:4321: [Errno 111] Connection refused
```

Said once as HQPlayer becomes unreachable, again after a minute, then at a
doubling interval up to hourly while it stays so, and once a connect goes
through again (`HQPlayer at … back after 0:42:10` — a connection taken,
which is not yet an answer); every try in between is a debug line
(`hqp_link.UNREACHABLE_SAID_AGAIN_S`, since 2026-10-21). An address chosen
meanwhile starts anew: reached at its first try, the line names how long
the one before failed (`HQPlayer at … reached; at … it was unreachable for
…`), and a failure there first is said as its own. The warning carries the
OS's reason, which depends on the host and its firewall: on one Windows
host measured, a closed HQPlayer port was refused at once from a Docker
node (after a second or two through the host's LAN address), while from
WSL in NAT mode the connect waited out its timeout — Windows dropped the
SYN. On that host itself the refusal of a loopback
connect came after about two seconds, past the connect's 2 s cap, so a
launcher there reads `timed out`.

**Solutions**:
1. HQPlayer runs on that machine (on a Linux node with the host agent, the
   HQPlayer screen starts it)
2. Its firewall lets TCP 4321 in (§ "Firewall")
3. "Allow control from network" is on in HQPlayer wherever the node is not
   on HQPlayer's own machine — a Docker node included
4. The address is the one picked: **Add device by address** in the Output
   picker probes it as an HQPlayer first

### Commands Not Working
A command HQPlayer refuses is said in its own words — in a toast, in the
HQPlayer screen's Diagnostics, in `GET /api/player/diagnostics/hqplayer`
(`client_errors`). HQPlayer 6 refuses every state change of an
unauthenticated client while it has no internet access ("not authenticated
and no internet access"); a fixed volume answers a volume command with a bare
Error (§ "Volume Control").

### Docker Connection Issues
The compose file you run maps `host.docker.internal` to the host (all four
ship `extra_hosts`); where that name does not reach HQPlayer, add it by the
host's LAN address in the Output picker — this machine's aliases are one
HQPlayer (§ "Finding HQPlayers").

## API Reference

See the HQPlayer Control SDK documentation (Signalyst, `hqp-control-*-src`) for the full XML protocol specification.

### Key Data Structures

`PlaybackState`, `RepeatMode` and `TrackStatus` live in
`backend/hqplayer_client.py`: `TrackStatus` carries the Status element's
readings, a reading a build does not send as `None`.

## Performance Notes

A query answers at once; a DSP change waits out HQPlayer's build, which
between rate families can take minutes — the playback waits up to
`hqp_link.BUILD_LIMIT_S` (600 s) before it says HQPlayer is not answering
(§ "Builds: a DSP change waits one out"). A library of ~40 000 files answers
`<LibraryGet/>` in about a second (§ "The HQPlayer library as a source").

## Security Considerations

**Current Implementation**:
- No authentication required
- Unencrypted XML over TCP
- Suitable for local network only

**Production Recommendations**:
- Use only on trusted local network
- Do not expose port 4321 to internet
- Consider implementing authentication if needed
- File paths transmitted in cleartext (use encrypted commands for sensitive paths)

## Credits

- **HQPlayer Desktop**: Signalyst (https://www.signalyst.com/)
- **SDK**: HQPlayer Control API SDK v5.29.2 (HQP5) / v6.0.1 (HQP6)
- **License**: the integration code is Sautium's own, under the
  PolyForm Noncommercial License 1.0.0 (`LICENSE`); the atlas's shipped
  data, `backend/hqp_atlas.json`, is CC BY 4.0 (§ The atlas)
