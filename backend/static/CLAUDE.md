# Web UI conventions (`backend/static/`)

The web UI is served directly by FastAPI. **Vanilla HTML + CSS + JS, no
build step, no npm, no framework** — we rejected a React migration in
favour of this simplicity, and Claude Design's handoff format is plain
HTML anyway (see `docs/design/reference/claude-design-bundle/README.md`).

### Design tokens

`backend/static/tokens.css` is the canonical design-system source. It
exposes colours, typography, spacing, radii, shadows, motion, and
safe-area tokens as CSS custom properties. Load it first on every new
page: `<link rel="stylesheet" href="/static/tokens.css">`.

The palette and type scale are **locked** per
`docs/design/POSITIONING.md §"Colour palette (v1)"`. Do not introduce
new colour tokens — use existing ones, or raise the question first.

### Scaling model — each layout one picture of its base design

Since 2026-12-08 (FLUID-SCALE-1, the owner's decisions of 2026-12-07 and
-08) the root font-size follows the viewport's width inside each layout's
band, so a screen shows its layout's base design scaled to its width —
text, rows, gaps and icons alike. `tokens.css`, the one place:

```css
:root {
  --base: 13; --design-viewport: 360;
  --frame-base: 16; --tablet-viewport: 818; --frame-viewport: 1280; --frame-max: 1920;
  --px: calc(1rem / var(--base));
  font-size: calc(100vw / var(--design-viewport) * var(--base));
}
@media (min-width: 600px) {
  :root { font-size: calc(100vw / var(--tablet-viewport) * var(--frame-base)); }
}
@media (min-width: 1024px) {
  :root { font-size: calc(min(100vw, var(--frame-max) * 1px) / var(--frame-viewport) * var(--frame-base)); }
}
```

| Band | Base design | Root |
|---|---|---|
| the phone, under 600 | 360 wide at 13px | 11.6 at 320, 14.2 at 393, 21.6 at 599 — no floor |
| the tablet frame, 600–1023 | 818 wide at 16px | 11.7 at 600, 20.0 at 1023 |
| the frame from 1024 | 1280 wide at 16px | 12.8 at 1024, 20 at 1600, 24 from `--frame-max` (1920) |

- **One picture per band**: what fits at a band's base width fits at
  every width of the band, so a check at 360, 818 or 1280 checks the
  band. The root steps where the layout changes: 599 → 600 is 21.6 →
  11.7, 1023 → 1024 is 20.0 → 12.8. From 1920 up the root holds at 24:
  a bigger screen is watched from farther away, up to a limit.
- **No floor** (the owner, 2026-12-08: small type on a sharp screen
  reads); a screen under 360 gets a smaller copy of the phone design.
- **Browser zoom is undone inside a band** — a page zoom narrows the CSS
  width the root follows. It shows only where it takes the width across
  600 or 1024 (a jump into the next layout) or while the width is above
  1920. On a phone a page zoom (Safari's aA, Chrome for Android's,
  Android's display size) never enlarges the page; pinch zoom is
  untouched. Accepted by the owner 2026-12-08; an in-app text-size
  switch is BACKLOG B-315.
- **The text is the design's size**: no browser rescales it on its own.
  `style.css` holds `text-size-adjust: 100%` on `html` and, `!important`,
  on `body`, because Chrome for iOS's Zoom Text writes it inline on
  `<body>` (2026-12-07).
- The knobs can be set live on `<html>` from a browser console, e.g.
  `document.documentElement.style.setProperty('--frame-max', '2560')`,
  to try a band on a screen; nothing is stored.
- `tests/test_web_ui_rules.py::test_the_phone_design_is_one_picture_at_every_width`
  pins the three lines, the knobs, no raw px in the sheets and no
  breakpoint under 600. The rendered proof is `scripts/ui-shots.mjs`:
  `--boxes` and `--proportion` (two widths of a band at equal design
  heights are one picture), `--overflow` (nothing past the edge), and
  `--page-zoom` / `--text-zoom` for the zooms.

Until 2026-12-07 the root was locked at 13px from 360 up: a wider phone
got more room around the same type, and the frame rendered 1:1 — a
phone wider than 360 then showed a different picture from the design.

### Layout modes — tablet / desktop

_Contract decided 2026-09-11 (`docs/design/INFORMATION-ARCHITECTURE.md`
§"Layout modes" has the chrome mapping and the reasoning). Status: the
tablet frame shipped 2026-09-11 at 768px and opens at 600px since
2026-12-08 (`tokens.css` sets `--layout-mode: tablet`; the chrome is
`style.css` § "Tablet layout mode"): 600 is the compact/medium boundary
(Material 3) — a foldable's inner screen, a tablet in portrait and every
phone in landscape take the frame. Tablet artboards live under
`docs/design/reference/wide-layout/`; the desktop is a later cycle._

One DOM, modes selected purely by raw-px media queries: `compact`
(< 600, today's mobile chrome) and `tablet` (≥ 600: left nav rail, the
mini-player as a bar right of the rail, the AI FAB above it, every
sheet as a centred 360-design-px card over a scrim). Each scales from
its base width (§ "Scaling model"); from 1024 the frame takes the 1280
base and the album's cover column stands beside its list (`style.css`'
1024 block). A `desktop` mode (docked right panel, `--panel-w`) is
reserved, not designed.

Every chrome offset derives from one set of per-mode variables — this
is the only place the breakpoint numbers and the chrome geometry live:

```css
:root {                                  /* defaults = compact */
  --layout-mode: compact;                /* read by JS, never by CSS layout */
  --nav-h: calc(56 * var(--px));         /* bottom nav; 0 on the tablet */
  --nav-w: 0px;                          /* nav rail; 80 on the tablet */
  --player-h: calc(60 * var(--px));      /* mini-player bar */
  --fab-clear: calc(72 * var(--px));     /* the FAB stays on the tablet */
  --panel-w: 0px;                        /* reserved for the desktop's docked panel */
  --content-max: none;
}
@media (min-width: 600px) { :root { --layout-mode: tablet; --nav-h: 0px; --nav-w: calc(80 * var(--px)); } }

body { --player-h-active: 0px; --fab-clear-active: var(--fab-clear); }
body.has-miniplayer { --player-h-active: var(--player-h); }
body.no-fab         { --fab-clear-active: 0px; }
body { --chrome-bottom: calc(var(--nav-h) + var(--player-h-active) + var(--safe-bottom)); }
#app { padding-top: var(--strip-h); padding-bottom: calc(var(--chrome-bottom) + var(--fab-clear-active)); padding-left: var(--nav-w); }
```

On the tablet `#more/<section>` routes are **modal**: `render()` keeps
the underlying route root mounted and renders the section into a window
(scrim + centred card, `--window-w` 360px for the first-level
sections, `--window-w-wide` ~560px for the gear screens) appended to
`body`; Back removes the window without re-rendering what is beneath.
The More drawer is the same DOM as on the phone, styled as a
content-height centred card with the card header (title + close).

**A section draws its header at its mount, its body when its data comes**
(since 2026-12-01, B-223): `sectionFrame(root, title, …)` in
`app-shell.js` draws the frame — the title and the way back — before the
renderer awaits anything, and returns its body; the renderer paints the
body with `paintBody(body, html)`, a refusal ("Could not load …") included.
A window is never a scrim over an empty card, no "Loading…" stands in for
a body, and a redraw of the same section keeps the header element (a tap
on its back lands where it went down). `paintBody` also keeps what a
person typed: a field with an id whose text differs from its markup's has
that text, its focus and its selection again after the redraw (a node's
word that redraws the AI screen while a sign-in code is pasted). HQPlayer's
screen draws its own header at its mount the same way.
`tests/test_web_ui_rules.py::test_every_section_draws_its_header_before_its_first_read`
fails when a section awaits before its frame.

On the tablet the three sheets keep `inset: 0` (that is the scrim) and
their inner screen becomes the card: `width: calc(360 * var(--px))`,
`max-height: calc(100% - 48px)`, centred, `border-radius: var(--radius-lg)`,
`box-shadow: var(--shadow-4)`, and `overflow-y: auto` moves from the
sheet to the screen so the card scrolls as a whole, cover included,
exactly like the phone. Now Playing's first view holds the player whole
(since 2026-12-19, B-468): `.np-player` (the cover through the transport
row; Similar tracks outside it) is bounded by the card, and on a short
window the cover alone gives up the room — a square inset from the card's
edges that stops at half the card, sized by its block as a size container
(`cqw`/`cqh`). Past that floor the player stands taller than the card by
its lines' height, which the sheet measures (`--np-below-h`, a
`ResizeObserver` in its init), so Similar tracks still follow the
transport row. `--shadow-4` is the fourth elevation step
(warm ambient drop plus a 1px light rim), added to `tokens.css` with
the frame.

Rules:

- **CSS owns the mode.** No `matchMedia`, no resize listener. Anything
  positioned against the chrome (FAB, guide puck, sticky filter bar,
  drawer, chat screen height) references `--chrome-bottom` /
  `--nav-w` / `--panel-w` — never its own copy of the sum.
- **JS asks, never decides.** A read of the live mode
  (`getComputedStyle(document.documentElement).getPropertyValue('--layout-mode')`)
  is allowed only where `[hidden]` would otherwise force a mobile-only
  behaviour. The tablet cycle needs none: a scrim tap closing a card is
  the same listener in every mode (in `compact` the screen covers the
  scrim, so it never fires).
- **One DOM per chrome element.** The nav, the More rows, the
  mini-player and each sheet exist once; a mode repositions them.
- **Document scroll stays.** The frame is fixed chrome plus variables,
  not a grid with an inner scroller.
- **Tablet layers, bottom up:** mini-player 49, rail 50, More card 52,
  section window and Now Playing 55 (never open together), the status strip
  56 (since 2026-12-23, B-576, over Now Playing since 2026-12-24, B-592:
  beneath a scrim it could not be read; the More card, the window and Now
  Playing start under it), then the task overlays a section opens — add-gear
  sheets 60, the assistant 100, the queue 110, the HQPlayer filter and modulator
  picker 200, a name's detail card over it 210 (since 2026-10-17), the
  comparison by ear over both 220 (since 2026-11-17), `<dialog>` in the
  top layer. Anything opened from inside a window
  sits at 60 or above; the ladder lives next to `.route-window` in
  `style.css`.
- The compact rendering must not change when a wider mode is added:
  `scripts/ui-shots.mjs --compare` against the 360 baseline is the
  proof.
- **A word that must fit a column of one mode** has both forms in the
  markup and the mode's breakpoint shows one — no script picks it, so
  nothing flickers. The album's Queue bar reads "Add to:" in the tablet
  band, where it sits in the meta column beside the cover, and "Add album
  to:" on the phone and from 1024 (`ALBUM_ASK`, `.ask-long` /
  `.ask-short`, since 2026-12-08).

### How to write sizes

- **Never write raw `px` for layout.** Use `calc(N * var(--px))` for
  ad-hoc values or a pre-built `--space-*` / `--text-*` / `--radius-*`
  token.
- Raw `px` is acceptable only for true 1px hairlines where crispness
  matters, or for absolute anchor points (e.g., `min-width: 600px` in
  a media query — media queries must use `px`). A hairline stays one
  pixel while the page scales; a box of stacked hairlines falls a
  fraction of a pixel short of the scaled picture, by design.
- An SVG's `width`/`height` attributes are CSS px: `style.css` sizes
  each one the markup uses in `--px` (`:where(svg[width="N"])`), so a
  new icon size adds its line there; a checkbox is sized in `--px` the
  same way.
- Durations (`--dur-*`) and easing curves (`--ease-*`) are time-based
  and do not scale.
- Line-heights are unitless so they multiply with font-size; tracking
  uses `em` so it follows local font-size.

### Typography

Two font families, served by the node (`fonts.css`, the woff2 files and
their OFL licences in `fonts/`) — never from a font service:

- **Inter Tight** (sans) — all UI prose, titles, labels.
- **JetBrains Mono** — numeric readouts only: BPM, sample rate, bit
  depth, durations, cosine-similarity scores. The mono+blue combo is
  the signature "technical precision" token — do not use mono for
  prose.

The cool blue `#4A7FA7` accent is **reserved for technical numeric
data and focus states**. Never for brand, CTA, or decoration — that's
amber's job.

### Implementing a screen — reference-first workflow

**Mandatory** before writing any screen markup or styles:

1. **Open the reference HTML** for that screen under
   `docs/design/reference/claude-design-bundle/project/`. For Now
   Playing it's `Now Playing v4.html`, with the five-button transport
   row of `Now Playing v5.html` (where the shipped UI puts the Radio
   toggle in Repeat's place); sessions cover the rest.
   Read the file **top to bottom** — DOM structure, every CSS class,
   every dimension, every colour. Do not implement from memory of
   what the design "felt like". The reference is pixel-perfect
   ground truth; producing anything looser is a process failure.
2. **Translate, do not paraphrase.** Each reference rule maps to our
   DS as: raw `px` → `calc(N * var(--px))`; `--color-*` and `--text-*`
   tokens stay; sizes that match an existing token use that token,
   sizes that don't get the explicit `calc()` form. Class names should
   stay close to the reference for grep-back-to-source.
3. **Inventory expected elements** before claiming "done". A list
   like "drag handle · chevron · menu · scrim · cover · lyrics btn ·
   title · artist · album+year (dim) · meta-row with divider above ·
   q-badge svg+H · key pill F + min · BPM num+label · energy +
   dots · progress 3px + circle head + halo · times mono blue ·
   total muted · repeat icon · transport prev 56 · play 68 · next 56
   · similar block with header divider · sim-rows with cover 44 +
   meta + score 0.94 + add btn" — every item must be present and
   styled, not paraphrased away.
4. **Cross-check tokens vs reference values.** When the reference
   uses `15px` and our DS has `--text-body: calc(15 * var(--px))`,
   prefer the token. When the reference uses `19px` (no token),
   write `calc(19 * var(--px))` explicitly — do not silently snap
   to the nearest token.
5. **Visual verify before declaring done.** Open both screens in a
   browser at 360px, and at the width of every tablet / desktop
   artboard the screen has, compare side by side. The user expects
   pixel-perfect parity; "approximately right" is a bug.
   `scripts/ui-shots.mjs` renders every route at each width into a
   contact sheet; `--compare` against a baseline proves the 360
   rendering did not move when only a wider mode was meant to change.

This rule exists because building from memory produced a Now
Playing screen that missed eight visible elements (lyrics btn,
divider line, scrim, repeat icon, similar block, etc.) and got
proportions wrong on most of the others. Reference HTML is
non-negotiable input.

### Reference bundle

`docs/design/reference/claude-design-bundle/` preserves the latest
Claude Design handoff covering the full MVP screen set: Design
System v1 HTML, all four Session HTML files (Session 1: shell +
Home + Now Playing mini/expanded · Session 2 v3: Discovery + Artist
+ Album + Queue + Genre · Session 3 v2: AI sheet + More + Profile +
Settings + HQPlayer · Session 4: Friends + chat thread), plus Now
Playing v4 and v5, the later single-screen handoffs (AI chat
master-detail, Artist albums sort, Profile gear sheet, Settings), and
gradient placeholders where the mockups had cover art (since
2026-09-12). Treat it as **reference for visual intent**, not
source to paste — recreate visual output in our tokens-based vanilla
stack.

### Navigation and screen architecture

`docs/design/INFORMATION-ARCHITECTURE.md` is the source of truth for
how the UI is laid out: the 4-tab bottom nav (Home · Discovery ·
Friends · More), the AI FAB overlay, the mini-player bar, the Now
Playing sheet state machine, URL hash routing, per-screen contents,
Play-vs-Queue action semantics, and the queue-history concept. Read
it before touching UI routing or screen layout.

**Navigate with `navigate(hash)` — never `location.hash =`, never an
`<a href="#…">`.** The URL stays hash-shaped, but a push is
`history.pushState` followed by `render()`, and a traversal (Back,
`goBack`, a window's `history.go`) arrives as `popstate`. WebKit on
iOS 27 — Safari and Chrome alike — turns a fragment navigation on an
http origin addressed by IP, which is how a phone reaches the node on
the LAN, into a full reload in a new process; Back then lands on the
old document's entry of the same URL and reloads that screen instead
of leaving it. `render()` is the router's one exit: a hash that names
no screen (`namesScreen`) is replaced by Home, and `sautium:route`
fires once the new screen is mounted. A screen-scoped listener
detaches on `sautium:route`, not on `hashchange`, which a push never
fires.

### View-layer architecture

The top-down rebuild against the new design system and information
architecture is **done**, and the legacy single-file prototype
`app.js` is **gone**. The frontend is these files in
`backend/static/`, loaded by `index.html` in this order:

- **`vendor/nacl-fast.min.js`** (TweetNaCl.js, public domain, vendored
  verbatim) and **`sha256.js`** — the primitives `auth.js` needs on a
  plain-HTTP origin, where `crypto.subtle` does not exist.
- **`auth.js`** — HMAC `fetch` monkey-patch, the boxed credential
  exchange (handshake → sealed login/pair → sealed token) with the
  node-identity pin, and the login gate (see Security Posture).
- **`app-shell.js`** — the bulk of the app: hash routing (`render`,
  `navigateToEntity`, `registerScreen`), every screen renderer (Home,
  Discovery, Artist/Album/Genre detail, Friends, chat, Now Playing,
  Queue sheet), the AI overlay, and most screen-scoped `fetch` calls.
- **`player.js`** — transport/SSE primitives shared across screens:
  the `/api/events` subscription (one multiplexed stream per tab:
  hello, status, preview, slots, reach, research, chat, mb, lb, artist,
  notice, identity, meter, library —
  `hello` opens every connection, the page's cue to re-state what it asks
  of the stream, and said on as `sautium:chat-changed`: a message that came
  with no connection up was told to nobody (since 2026-12-23); `library`
  carries the Library's words, handed on as `sautium:library` to
  `libraryWake`) plus `window.playerCmd`, `window.playTrack`,
  `window.togglePlayPause`, `window.fetchPlaylist`, `window.currentPlaylist`,
  `window.meterWanted` (the peak meter on the HQPlayer screen).

**A tab holds one stream.** A browser keeps six connections to a host
over HTTP/1.1 — the Web UI's origin is plain HTTP (CLAUDE.md rule 8), so
there is no HTTP/2 to share one — and every tab of the node's origin draws
on the same six. A request made while they are all held by streams waits
in the browser, signed as it was made, until one ends; the node then
refuses it as stale (B-218: two tabs on the AI screen held eight, and the
master's log read 542 s; B-224: with the Library's own stream beside
`/api/events`, three tabs held six). A tab holds `/api/events` alone; the
Library's words ride it (`{"t": "library"}`), and a screen's word rides
among them by name (`libraryWake.onEvent`, the server's
`_tell_library_streams(<name>)`) — a screen opens no stream of its own. A
word the page says about its connection (the load it shows, its AI search)
names the connection by the `stream` word's id. The browser output's
channel (only while that tab is the output) and the Last.fm sign-in's
(only while its sheet waits) are the only others, and
`tests/test_ai_screen_js.py` lists them; a chat turn's reply is its
own request, which holds a connection only while the turn runs
(reattached by `/api/chat/sessions/{id}/stream`).

**A stream's opening has a bound, and the node's return is an event** (since
2026-12-23, B-586: an opening swallowed by a dead link was waited for without
end, under the word "reconnecting…"). `sseStream` gives an opening up after
15 s, the next after 30 s; it, and a stream silent for 45 s, end the reads
since which the node gave no sign (`linkDied`: they hold the six connections),
never a change. An answer that breaks off in its body is a `NodeSilent` too.
The first sign of the node after a request that did not get through raises
`sautium:reached` on window, and a screen that says "reconnecting…" asks again
at it: `drawUnread(screen, err, notFound, again)` for a screen whose payload
could not be read, `homeShelf` for a shelf.

**In the tab that renders the output, the `<audio>` is the truth** (since
2026-12-22, B-552): whether its track plays is the element's word, laid over
the node's status in one place (`asRendered` in `player.js`), and its Pause and
Seek are the element's own, inside `playerCmd` / `playerSeek`: a screen calls
those and never posts a Pause or a Seek itself. The node hears of them by the
element's event. A stream still to come is the element's to wait for as well
(since 2026-12-22, B-557): an entry marked `coming` is the slot's address, whose
request the node holds until the stream lands (`browserRenderer.coming`), and
nothing fetches it ahead.

Keep transport primitives in `player.js` and screen logic in
`app-shell.js` — don't reintroduce a third catch-all module. The view
layer proper is `index.html` + `style.css` (+ `tokens.css`). Older
notes or commits that say `app.js` mean "now `app-shell.js` +
`player.js`".

### Guidance trail — pointing at a pending action

A node knows what still needs a human — a list of task ids, which it
says among the Library's words (`guidance`: at connect, and whenever
the set changes; since 2026-11-24) — and the view layer knows where each
one lives. The page asks `GET /api/settings/guidance` once, for its first
paint, and never at a wake. `guide` in `app-shell.js` paints an active task on **every**
element carrying `data-guide="<task-id>"`, so the user follows one
amber dot down the hierarchy — More tab → drawer row → the control
itself — instead of hunting for it. `data-guide="*"` marks a step
that stands for "any open task", which is all the tab bar can
honestly say from outside the drawer.

To point at something new:

1. Add the task id to `_guidance_state()` in
   `backend/routers/settings.py`, with the rule for when it is done.
   The rule belongs there, next to the workers that satisfy it —
   three surfaces re-deriving it from raw counters would drift, and
   a trail whose steps disagree points nowhere. Whatever the rule reads
   must say when it changes — a Library wake
   (`notify_library_subscribers()`), `NOTIFY sautium_identity`,
   `NOTIFY sautium_notices`, or — said in-process, since no NOTIFY reaches
   a listener that stopped — a listener's stop (`db_pool.listen_stopped`),
   or the launcher's word on its own loops (`db_pool.launcher_stopped`):
   the trail is computed again at those, and at nothing else.
2. Put `data-guide="<id>"` on each element along the path.
3. Call `guide.paint()` after that markup is built (renderers do
   this at the end; the drawer does it on open).

A task whose completion is a judgement rather than a state we can
read (visiting a screen IS the whole of it) is retired with
`guide.seen(id)` and must be listed in `_GUIDANCE_DISMISSIBLE`. **Where the
block it leads to stands past the fold, the visit is the block on screen,
never the screen's opening** (since 2026-12-22, `listening_accounts`): the
block's last row carries `data-guide-scroll="shown"`, and the task is retired
once that row is in sight above the line the puck rests on. A block of several
controls none of which comes first — Profile's Listening services: Last.fm and
ListenBrainz — carries its dot on its label; and the marks of a screen that
was shown stand until it is drawn again, so the dot does not go out as the
person arrives.

**A task has a severity** (since 2026-12-11, the owner's word at B-379): a
fault — something of the node broke and stays broken until its fix — is
listed in `_GUIDANCE_FAULTS`, and the answer names it in `faults`. Its marks
are red (`is-guided-fault`, `--color-negative`, the colour a fault's state is
said in), and an element marked for both a fault and a step to take shows
one dot, red, at every level. Every other task is guidance, amber.

**A notice lights no trail as such** (since 2026-11-27, NOTICES-HOME-1):
a network line needs no attention, and every other state shows on its
own domain's screen. A notice whose state asks something of the person
that a page opened after its onset would never tell gets a task of its
own pointing at its control: `update` (a release offered — More tab, the
Profile row, the Update button; retired by the visit, again for a newer
release) and `support_request` (a support request waiting — More tab, the
Sync row, the Support row's Review; done when answered or expired), beside
`ai_signin` (an agent signed out) and, since 2026-12-11, `listen_stopped` (a
listener of the node, or of its launcher's process, stopped after an error
until a restart — More tab, the This machine tile, Restart Sautium — where a
launcher restarts the node, the tile, the line saying how; done by the
restart, B-379, B-390). There is no
`notices` task.

A control that sits past the fold also gets `data-guide-scroll`.
That attaches the **puck**: a handle that rides the bottom of the
viewport while the target is out of sight, lands exactly on it as it
scrolls into view, and slides under the block the control stands in —
the card it points into is the thing that hides it. Tapping it scrolls the target to the puck's
own resting place, so the button arrives under the finger that asked
for it. It is `position: sticky`, never a scroll listener: the rail
is an out-of-flow strip from the top of the screen down to the
target's centre, and a sticky box cannot leave its containing block,
so the puck physically cannot drift past the target. The one
measurement is the rail's height, re-read by a `ResizeObserver`. The
scrollport is whatever scrolls the screen — the document on the phone,
the section window's body on the tablet — so inside a window the puck
rests above the window's own edge (`.route-window .guide-puck`) and the
tap scrolls that body, not the document.
The tuck is the block's, not the control's (since 2026-12-11, B-409; the
owner's design): while the control is guided its card — a `.form-group`,
an `.hqp-section` — or, on no card, its own `.btn-row` rises over the rail
(`style.css`, beside `.guide-rail`), so the puck and its shadow go under
the card's opaque ground whatever the control's width; the puck slides
under the card's top edge as that edge reaches it. A control that takes a
puck stands in such a block
(`tests/test_web_ui_rules.py::test_a_control_the_puck_points_at_hides_it`);
a transparent one on no card needs its own ground
(`.btn-secondary.is-guided`).

### What the page may load

Every page of the Web UI carries a Content-Security-Policy
(`backend/csp.py`, enforced since 2026-11-03 after a report-only stage)
naming the node's own origin alone:
the browser refuses any other load it governs, and any frame around the page
(`X-Frame-Options: DENY` beside it). Every load must be
the node's: a script, sheet or typeface under `/static/`, a cover through
`coverUrl`/`artSrc` (an outside one is fetched by the node), an API call or
event stream by its node path. An artist's round place is
`artistAvatarInner`'s everywhere (since 2026-12-22, PHOTO-FREE-2): his photo
over his initials, and where he has none the sleeve of his best-known own
album (`covers/own-album`), drawn square inside the circle so that nobody
takes it for his face; no payload names a cover for it. His name under it,
and in every list of artists, is `artistNameHtml`'s (since 2026-12-25,
LATIN-NAME-1): where the payload has a `latin` (`sql_queries.ARTIST_LATIN`)
it stands after the name in brackets, dimmed, each in its own `<bdi>`; the
name gives up no room for it, and with none there is no empty place. On his
own page it is a line under the name (`pageNameHtml`). Every `<img>` of a
photo is built by `photoImg` (`data-photo` its artist). **A photo that is
not there keeps its place** (since 2026-12-22, PHOTO-FILL-1): its `<img>`
hides, or wears its `data-cover`, `data-away` on it either way, and is never
removed, because the node
brings what a page showed and says each photo that came (`photos` among the
Library's words) — `fillPhoto` loads it out of sight and then puts it in
every place of the artist, so nothing flickers — and at each connect the page
asks once more for what it misses. No screen re-asks a photo on its own. A photo
from Wikimedia Commons is never on the artist page without its credit line
(`photoCreditHtml`), which `wireArtistPhoto` keeps with the photo. A new kind of load — a `data:` or `blob:`
image, a worker, a frame, `eval` — changes the policy in the same commit,
with `tests/test_csp.py`; `scripts/ui-shots.mjs` lists what each screen
violates in `csp.log`. Inline `on*` handlers and `style` attributes are
still allowed (`'unsafe-inline'`), and each one more is one more to move
when that goes: prefer a listener and a class. The policy leaves alone
`preconnect`, `dns-prefetch`, `prerender`, speculation rules and every
navigation: the page carries no such hint (`tests/test_web_page.py`), and a
link or `window.open` to another site is a person's click.

### Native dialogs are an anti-pattern

**Never call `alert()`, `confirm()`, or `prompt()`.** Browsers
render them with the OS chrome (white panel, default sans-serif,
"localhost says" prefix on Chrome), which breaks the design
language the rest of the UI is built in — colour palette, type
scale, dark theme, terracotta accents all disappear the moment one
of these fires. They also block the JS event loop, can't be styled
or animated, can't carry rich content (icons, formatting, links),
and on mobile they're an interaction trap.

Use the HTML equivalents wired into the design system instead:

- **`window.notifyDialog({ title, message, kind })`** — replaces
  `alert()`. Single primary button, `kind` is `'error' | 'success'
  | 'info'` and tints the title via `.confirm-title.<kind>`.
  Returns `Promise<void>`.
- **`window.confirmDestructive({ title, message, confirmText,
  cancelText })`** — replaces `confirm()` for irreversible actions
  (delete friend, drop scan, reset key). Returns `Promise<boolean>`.
- **For text input** (`prompt()` replacement) build a small overlay
  in the `add-gear-sheet` style — see `openEmailVerifyFlow` and
  `openAddDeviceSheet` in `app-shell.js` for the pattern.

Both dialogs live in `app-shell.js` and share the `.confirm-overlay
/ .confirm-sheet` shell in `style.css`. The `kind` accent, the
`.confirm-actions.single` modifier and `.confirm-choice` (a sheet that
offers more than one act: each a whole-width button with its consequence
under it, Cancel last and focused — Profile's Sign out) are the extension
points — add to those rather than minting parallel dialog systems.

Native dialogs are acceptable **only** when no HTML equivalent is
reachable — e.g. inside a Web Worker, or before `app-shell.js` has
loaded. In those rare cases, leave a `// native dialog: <reason>`
comment next to the call so future readers see it was deliberate.

Always escape user-controlled data with `window.escapeProfileHtml()`
before passing into `message` (both dialogs render `message` as
HTML so a `<b>highlight</b>` works — XSS is the caller's
responsibility).

### A double-tap is one tap

Users bring the double-click habit from the desktop, and a tap on a slow
network gets repeated. Every side-effecting handler therefore makes a
second activation impossible while the first is in flight — never
"detect and skip" as the primary fix. The primitives, all in
`app-shell.js`:

- **`onceInFlight(el, fn)`** — the busy latch (`data-busy` on the
  element). Wrap the WHOLE flow, dialog included
  (`onceInFlight(trigger, async () => { const ok = await
  confirmDestructive(…); … })`): a double-tap on a row that opens a
  confirm must produce one dialog, not two stacked ones. Choose the unit
  that the second tap would land on: the queue's `×` latches the LIST,
  because the optimistic re-render puts the next row's `×` under the
  finger. Enter/keydown paths call the same guarded `submit()` and check
  the button's `disabled` first. `playerCmd`/`playTrack` in `player.js`
  carry their own per-command latch. A latched button looks latched:
  `disabled` takes its class's disabled look (`.btn-primary`,
  `.btn-secondary`, and `.profile-btn` since 2026-12-21), and the button
  whose answer is in flight may spin (`.is-loading`) — the data terms'
  Accept on a slow first start looked live and read as a click that did not
  take (TERMS-CLICK-1).
- **`serialized(key, fn)`** — a per-key write chain for settings and
  toggles, so rapid on-off-on lands in tap order and the server ends
  where the finger left the switch. A toggle reads its own DOM state
  (`el.classList.contains('on')`), never the value captured at render —
  `flipSwitch`, the one a switch that flips at the tap goes through
  (§ "Notices", since 2026-12-23). A write that fails is its caller's: the
  promise it gives back is never caught inside.
- **`claimFresh(key)`** — a freshness token for refreshers (`const fresh
  = claimFresh('hqp.load'); … if (!fresh()) return;`): a slow earlier
  response never repaints over a newer one. Same idea as Discovery's
  `_activeQueryId`.
- **`goBack(fallback)`** — the only way to go back. It latches until the
  browser's `popstate` lands, so a double-tap on the chevron is one step.
- **Open/close toggles check `e.detail > 1`**: the second click of a
  desktop double-click repeats the first intent, it does not close what
  just opened.
- **Confirm bars stay up until the request settles**, buttons disabled;
  closing the bar first brought the play target back under the second
  tap. Where a confirm replaces the trigger in place (the chat row's
  trash → Delete/Cancel), the harmless button sits where the trigger was:
  the second tap of a double-tap cancels, and no pause arms the buttons
  (the owner, 2026-12-11, B-370 — the Output picker's renderer × is the
  same bar, its question a neutral line that names no item).
- `html, body { touch-action: manipulation }`: no double-tap zoom. And a
  press selects no words (`style.css` § "A tap is a tap", since
  2026-11-14): everything that takes a tap — the press feedback's own
  selector list, so a tappable that joins it dips and selects nothing —
  is `user-select: none` with `-webkit-touch-callout: none` everywhere;
  on a touch screen (`pointer: coarse`) the whole app is, but what is
  there to be read or typed (a Why? sheet and every dialog, the
  assistant's answers, a chat's messages, a bio, HQPlayer's log, every
  field — add a prose class to that list and to the one after the press
  feedback's, which gives a link inside prose its selection back). Text a
  person needs to
  copy (a code, an error's details for support) carries a copy button —
  `[data-copy-text]` / `[data-copy-from]`, the page's one copy handler —
  never a selection to make by hand.

Server side, a create that a double-tap could duplicate is made
idempotent instead (an empty chat is reused, a radio start is
single-flight, a pending Last.fm flow is handed back, a queue slot is
removed by index AND track identity).

### Press feedback — one dip for every control

A tap answers the same way everywhere: the pressed control dips to
`filter: opacity(0.55)` and fades back (`style.css` § Press feedback,
decided 2026-09-26). The UA tap highlight is off — Chrome on Android
lays a translucent blue box over anything with a hand cursor — and no
control has a press look of its own: no tint, colour or scale on
`:active`, even where a reference HTML draws one (the bundle's
`.icon-btn:active { color: amber }` is not translated).

- Buttons, links, selects and summaries dip by tag; a tappable of any
  other tag (a `div` row, a `span` chip) joins the selector list there.
- Only the innermost pressed control dips (`:not(:has(&:active))`), so a
  `+` inside a row never dims the row.
- The dip is a `filter`, so it multiplies with a control's own `opacity`
  (phantom, disabled, breathing) instead of replacing it. A control that
  needs a filter of its own sets `--own-filter` (the hero icon buttons'
  shadow), never `filter`: the press appends its dip to that list. One
  that declares its own `transition` lists `filter` in it.
- WebKit on iOS paints `:active` on a touch only while the page listens
  for touches: the passive no-op `touchstart` listener in `app-shell.js`
  `init()` is what makes the dip show on an iPhone.

### A sheet drags down

Now Playing and the More drawer leave by a drag down on a touch screen
(since 2026-12-13, B-418): `sheetDrag(root, { card, zone, close })` in
`app-shell.js` — one pointer stream, the sheet's own close, a settle that is
a CSS transition ended by its `transitionend` (none under reduced motion).
The script sets `--sheet-drag` alone; the stylesheet maps it onto the box
that moves in each layout. A control inside a sheet that drags (a scrubber,
a slider) carries `data-own-drag` — a field needs none — or a drag that
lands on it moves the sheet; a sheet's header zone is `touch-action: none`.
`tests/test_sheet_drag_js.py` runs the sheets as written on
`tests/dom_page.js`, a page under Node for app-shell's sheets (B-242).

**A handle promises the drag** (since 2026-12-15, B-450, the owner's
answers): every sheet that draws `.sheet-handle` leaves by it, and a sheet
that does not drag draws none.

- The add-gear family wires it with `addGearDrag(overlay, close)` right after
  its own close is made — the overlay is the scrim, `.add-gear-sheet` the
  card, the handle and `.add-gear-head` the header; the card of a filter's or a
  modulator's name the same on `.hqp-card` / `.hqp-card-bar`. `close` is the
  sheet's own, the one its × runs (a picker's answers no pick, Backup's stops
  listening): a half-filled form drops what was typed, as the scrim and × do.
  A new sheet of the family is wired the same way, or
  `test_every_sheet_with_a_handle_drags_through_its_own_close` fails — it
  counts the wired sheets and holds each one's close to its ×'s.
- While the data terms ask, a drag is **Not now** — the button's own answer
  (`reply`); opened from Network after Accept, a close. A close may return
  its promise: the sheet stays away until it settles, and one the node
  refused springs back with its words; a drag while an answer is in flight
  waits for that answer and gives none. The identity sheet's drag is its ×
  (it has no scrim close; the node's next word asks again).
- No drag, and no handle: the full-screen sheets (Queue, AI assistant, the
  filter and modulator picker, Peak meter, Compare by ear), every
  `<dialog>` card (`confirmDestructive`, `notifyDialog`, the details cards,
  Sort albums by, Pick variant) and the tablet's section windows.
- On the tablet no card draws its handle — More's nor the add-gear family's;
  the card's head takes the handle's room, so the title stands where it
  stood, and the head still drags.

### What a person typed is never lost

(since 2026-12-23, B-586: a refused chat message, gear note and profile were
gone from the screen.) A field empties when the node has the words, never at
the send (the assistant's does: its words stand in the thread). **`typedHere`** keeps them by key for the page's life: `hold` at each
input, `get` at the draw, `taken(key, words)` at the node's yes, which drops
them only if they are still those. Words a page prepares for him to finish and
send ("Wrong name?" on an album) are held there too, under what he has typed. **`fieldLimit(field, line, max, over)`**
says a limit under the field while it is typed, by the node's own count
(characters, trimmed), and cuts nothing: no `maxlength` on a text, which cuts
a paste in silence (a name's field keeps its own). A refusal is said in the node's words, `refusalWords(resp)`. Several
lines are a `textarea` that grows; Enter does what it did.

**Text of any script**: what a person or a tag wrote keeps its own direction
(`unicode-bidi: plaintext`) at the screen's own edge (`text-align: left`), and
a long word breaks in its line. **An address from outside** is drawn by
`outAnchor(url, inner)` or read by `outLink(url)`, which know http and https
alone; the node keeps no other (`outside_text.web_address`).

### A thread is read by place and drawn message by message

(since 2026-12-24, B-591.) A friend's chat opens on its newest page and the
older ones come as the reader climbs (`renderChatThread`): the thread's top
within a screen of what is in sight asks for the page before the first message
shown, and a change reads from that message on, never a count of rows
(`routers/p2p.py get_messages`: a message's `key` is its place). What is far
above the reader is let go at the next change. The thread scrolls from its end
(`.thread`, a reversed column), so nothing put above him moves him: the way
for any list that grows upward, since correcting `scrollTop` after the fact
stops a phone's running scroll. Only messages that changed are drawn
(`threadRows`, `draw`).

### A button stands only where nothing will change without the person

(the owner's rule, 2026-12-23, for every screen.) While something is under way
its card is words alone, and what comes in takes the place of the words, never
of a button under a finger. Nothing is drawn before its state is known: no card
that the next answer replaces. An empty Home (`homeWhy`) is the example.

### Unavailable for now keeps its place

A control that waits for something under way is never hidden and never moves
the layout when it comes (since 2026-12-22, TILE-PENDING-1, B-556; the
owner's rule). `setPending(el, on)` in `app-shell.js` is the one look —
`.is-pending`: dimmed, a slow breath of opacity alone, still under reduced
motion — with `aria-disabled`, on a control whose label is `--color-text`
(muted text falls under 4.5:1 at the look's dimmest). It is no dead button: a
tap says why. It says "this very thing is being prepared", so it is worn only
by what waits: never by a neighbour of the same screen or of the same moment.

- What needs the AI models carries `data-needs-models` and nothing else: one
  painter (`paintNeedsModels`, after a screen's draw and at every hardware
  answer) and one tap (the stage's own line, the way to This machine) serve
  them all — ordinary where the models run, pending while they are on their
  way (`models_coming`, the node's judgement: HARDWARE-TIERS § 7), hidden
  where the node will not have them. No screen derives it from `nano`, a
  phase or a 409 of its own.
- What does not need them never waits for them: the offline databases (their
  own answer, `nodeDatabases`), a switch that is a setting.

### Notices — messages that need no decision

A dialog is for a decision, or for an instruction that must not be
missed. Everything else goes through `window.notices` in
`app-shell.js`, which lives next to the dialogs and shares their
visual language.

**Now Playing shows state only; what happened is a toast** (the owner's
rule, 2026-11-11, made true everywhere 2026-11-14). Now Playing — the
sheet and the mini-player — shows the player alone: the track, its
format badges, the progress, the controls. Nothing that happened is
written there: no line, banner, tag or explanatory button under the
badges, whatever the feature (the box that held "Building the filter…",
"Play resumes at …", "Why didn't it play?" was removed that day, with
its mechanism). Another app took the output, a play failed, HQPlayer
builds a filter, a renderer is being attached again: each is a toast in
the form of the "audio output unavailable" one, raised wherever the
person is in the UI. `tests/test_output_events_js.py::
test_now_playing_renders_no_notice` fails when Now Playing's meta row
gains an element or its status handler reads a key a notice rides on.
While the node is not heard the player stands as the node last said it —
its second, its button, no 0:00 and no Play — and the strip over the sheet
says why (since 2026-12-24, B-592: `sheet.nodeAway`; a tap asks for what the
button shows, and a seek the node does not take goes back).
If a design page or a prompt asks for a message on Now Playing, say so
and stop for the design session.

- **`notices.toast({ kind, title, text, why?, action?, key?, lasting?,
  passive?, tag?, heard? })`** — the passive toast (no button) takes **no
  pointer events**: a tap goes to whatever is beneath it, so it never
  blocks a control and the second tap of a double-tap cannot land on
  it. It is narrower than the screen header (272 design-px, centred) so
  the corner buttons stay uncovered. One at a time on the phone, three
  on the tablet; the rest queue. A toast never competes with a
  decision: while a `<dialog>` is open the queue waits and drains on
  its close. `key` coalesces — a repeat updates the live toast instead
  of stacking.
- **A toast has at most two buttons, in one order everywhere: Why?,
  then one action** (since 2026-11-14), and a close after them. `why`
  is a function — the explanation (a sheet, the screen that holds the
  reason); `action` is `{ label, run }` — the one thing to do about it
  ("Audio output" for an output that does not answer, "HQPlayer
  settings" for a filter or a rate HQPlayer refused: it opens the
  HQPlayer screen with the picker that needs changing,
  `openHqpSettingsAt`). Never an action labelled "Why?", never a third
  button: a toast that seems to need one needs a sheet behind its Why?.
  A press on either button takes the toast with it. Either one opts the
  toast back into pointer events, with the close and a hover pause.
- **A condition that lasts is a `lasting` toast** (since 2026-11-14):
  no timer — it stays until its close or until the party that raised it
  says the condition ended (`notices.resolve(key, tag)`), so nothing is
  lost to ten seconds and nothing needs a place on a screen to live in.
  `tag` names what it was raised for: that party ends its own toast and
  no newer one under the key. News never waits behind it — with every
  place taken, a lasting toast on screen steps aside for a new toast
  and returns when the place frees, unless its condition ended
  meanwhile. One that ends by itself (a build, a reconnect) is
  `passive`: no close, no taps. `statusToast(key)` is the pattern for a
  condition the player status says while it lasts — raised once as the
  status first says it, its words redrawn in place while they change
  (`notices.amend`), gone with the status that says it no more, and
  never raised a second time for the person who closed it. An instance
  it told that stands again where a later one stood (a takeover, once
  the refusal over it ended) is redrawn into the toast still up
  (`stand`). The backend must say the condition on every status while it
  lasts: the manager's own stopped status after a queue edit carries an
  attached output's words on for that (`_emit_idle_status`).
- **`notices.strip(key, html | null)`** — a long-lived condition
  (the link is down). Fixed to the top of the viewport so it stays in
  view at any scroll position (a phone waking mid-page must still see
  it); `#app`, the toast lane, programmatic scrolls, Now Playing and a
  section's window and, on the tablet, the More card start beneath it
  through `--strip-h`, the one measurement (a `ResizeObserver` in
  `init`), so it covers nothing. Gone the moment the party that raised
  it clears its key. The link's strip names an update under way while
  the node is away (since 2026-12-12, `updateWatch`): the node's last
  word and the page's own clock, never a read. `updateWatch.paint` alone
  says what it reads: the clocks (next), the update, or a link lost.
- **A request the node did not answer is said in one place** (since
  2026-12-23, NODE-AWAY-1, B-576: a tap in More while the node was stopped
  did nothing, silently). `auth.js` throws `NodeSilent` for it, in the
  page's words; where nobody catches it and it was a change, or came of a
  tap (`onceInFlight` marks it), the one `unhandledrejection` listener
  beside `notices` raises one toast under one key. So a handler of a tap
  **catches nothing it has no words for**: no `catch` that logs and goes on,
  none that repaints. One with words of its own for a silent node keeps
  them. A new word never says that nothing was done: an answer lost on its
  way back looks the same. So the title over a lost answer names the thing
  ("Benchmark", "Audio output") and the text is `unansweredChange(done)`: "It
  may have … all the same" (since 2026-12-26; "The benchmark did not start"
  and its like stand over a refusal alone). A change the page sends **by
  itself** catches its own, or it would speak with no tap. What was drawn
  ahead of the answer goes back:
  a switch through **`flipSwitch(el, key, write, …)`** (to what the node
  last said, never to the opposite of the last tap; a refusal is said as
  "Not changed"), a row or a button through **`drawnAhead(back, send, { key,
  title })`**. A press says a refusal, in the node's words: the way is
  `takenOrSaid(r, key, title)`, which those two call. An answer thrown away
  is a press that did nothing and said nothing (until 2026-12-25,
  PLAY-MEND-2, a database's Download refused for want of room was one).
  **Two clocks more than a minute apart are not silence** (since 2026-12-23,
  PRECHECK-1 B3: the door refuses every signed request as `stale-ts`, and
  the page called the link lost). A request refused as old while this
  device's clock still calls it young throws `ClocksApart`, a `NodeSilent`
  with words of its own; `Sautium.auth.clocksApart()` holds them until the
  node takes a request again, and the strip, the toast and every screen's
  own text for a silent node (`unansweredWords(words)`) say them. The page
  never signs by a time the node gives. `tests/test_node_silent_js.py`.
- **Each notice in its own domain** (since 2026-11-27, NOTICES-HOME-1;
  the owner's find of 2026-11-26: a disk and "Updated to 0.2.20" among
  Sync & P2P's rows — Network since 2026-12-08). Every derived notice names its `domain` where the
  server derives it (`_notice_items`: `network`, `enrichment`, `library`,
  `streaming`, `hqplayer`, `assistant`, `support`, `account`, `node`) —
  the page keeps no list of keys. **Network draws the network's lines
  alone** (`_renderNoticeRows`: the slices, MusicBrainz's confirmations —
  its own background conditions, needing no attention, a timed toast at
  their onset). **Every other state is a lasting toast at its onset**
  (`tag` = its onset), gone with the snapshot that no longer carries it,
  and **its standing state shows on its own domain's screen as that
  screen's state**: the folder's row, the disks and the files no scan could
  add (their list one level down, `more/files-not-added`; beside it, no notice's,
  `more/files-not-analysed`) in Settings › Library,
  the media tools under Analyse library, the providers on Beyond your
  library, the Benchmark's marks and Diagnostics on HQPlayer, the
  sign-in on AI assistant, the Update on This machine, Support's
  Review, the services' pauses on Background enrichment's line. A state
  the channel holds is drawn there from the channel itself
  (`noticeState(name)` → `NOTICE_STATES`, drawn again in place at every
  snapshot), never derived a second time. The connect-time snapshot
  toasts no state: a page opened later shows the state, not a stale
  message. `tests/test_notices_home.py::
  test_network_draws_no_notice_of_another_domain` fails when a
  notice of another domain comes back to Network.
- **A report is seen at its toast.** A `report` (`_REPORTS`: a run put
  back, a comparison not put back, wrong passwords or pairing codes, an
  update's end, an under-voltage, and since 2026-12-01 the outward changes
  a paired browser makes — `CHANGE_REPORTS`: the AI key, an agent's
  sign-in, the account email, an invite link with rights or widened, and
  since 2026-12-13 a sign-in link that signed a device in; since
  2026-12-24, on the maintainer's node, the network's mail guard shut; since
  2026-12-25, on a Docker node, a restore that was cut and is settled) is an
  event the server keeps until it is seen: unseen, it toasts whatever the
  snapshot — the connect-time one included — lasting, and its close or
  button posts `POST /api/settings/notices/{key}/seen {since}` (`toast({
  heard })`), so every page drops it. "Updated to 0.2.20" is over: a timed
  toast, seen as it is told. A change report is not told on the page that
  made the change while it holds that page's own changes alone — the
  first, or the next of a run nobody else's change broke; that page's
  confirmations said them (`notices.ownChange`: the request carries a name
  the report brings back as its SHA-256; `_quietOwn` keeps the run over a
  reload); it is not marked seen there either, so the person's other pages
  still tell it.
- **Explain at the point of consequence** where one exists: the bare
  artist card carries `[data-discography-pending]`, not only a toast.

The active set comes from the server as a **snapshot** on
`/api/events` (`{"t": "notice"}`), derived in
`backend/routers/settings.py::_notices_state()` from the cooldown
ledger, the slice cycles' status rows (`mb_slice.status`,
`lb_slice.status`), the row that says peers' records wait for room on the
database's disk (since 2026-12-23 `network.no_room`: `desktop/p2p/intake.py`,
its free space read as it stands), the music folders (since 2026-11-26 one look each of
the library's folders: owned files known, the folder not answering), the media binaries on PATH, the
stream providers' health (`streaming.service.provider_health`), the
providers that stepped aside by their own word (`providers_aside`, since
2026-11-14: the provider's state read as it stands, its own id for the key
and its module's words for the copy, with Check again as the action), the
HQPlayer output's playback trace (the same failure three plays in a row,
`playback.hqp_diagnostics.failing_run`; the files HQPlayer refused of the
last batch it was handed, `refused`), a benchmark run cut short whose
put-back the owner's own change superseded (what HQPlayer still holds of
its test settings, `playback.hqp_benchmark.left_notice`), a run HQPlayer
went away under, put back whole once it answered again (a report, gone once
seen, `restored_notice`), a run whose put-back could not read the mode it
measured or set the owner's selection there back, until that mode is judged
at HQPlayer's nearest rest or a new run's start (`unchecked_notice`), one
whose check left HQPlayer in that mode, until it is back where it was found
(`stayed_notice`), a queue that meets a rate HQPlayer cannot reach, or may
not, while a track of it that can play plays or is paused (the check the
HQPlayer backend holds, `rate_notice`, since 2026-10-18) and the CLI agents'
sign-ins (`claude_code.auth`, `codex_cli.auth`: while the assistant runs on one, or
gear research waits for Claude Code — the gear chips and sheet say so in
place, and the `ai_signin` guidance task lights the trail to the Sign in
button until the sign-in is back) — the
rule for WHEN a condition exists lives there, the words and the clock
(local time, mono) live in `NOTICE_COPY` here — but for the rate check's
notice (`hqplayer.rate_check`), whose words are the rate check's own
(`backend/hqp_rate_check.py`, one place for every word it says), carried in
its `data` as phrases its `NOTICE_COPY` entry draws, and for a provider that
stepped aside (`streaming.aside.<id>`), whose title and text are its module's,
carried in `data` as plain text `asideNoticeCopy` escapes. A copy may name an
`action` (`{ label, run }`): the notice's toast carries it, and a network
line's row on Network too (since 2026-10-21), as a `.btn-link` beside the
title — the toast's label, doing what the toast's button does; the row's
text still names the reason itself. `renderNetwork` runs a row's action from
one listener on the block the rows are redrawn in, through `notices.act`:
the notice's toast, shown or queued, goes as its own button would close it,
and the action runs. A condition with no
ledger
keeps its `since` in `_derived_since` (`routers/settings.py`); its
producers wake the channel on the bad AND the good transition. The music
folders: every stream derives the set on every wake, so the readers share
one look run by a worker thread (`scanner.folders_unreachable_now`, a look
at each folder of the library since 2026-11-26) and wait
for it a few seconds at most — a look that takes longer reads as a dead
mount, unless a newer word says the folder answers — and the derivation
never wakes the channel itself (on a flapping share it would wake itself
without end; a change only a request's derivation saw reaches the open
tabs with the next wake). Its producers do, when their answer differs from
what the notices show: a scan's refusal, the prune, Library opened, a
library file served or found missing — by the browser's route or, since
2026-11-24, by the media proxy's `/file/{token}`; never a transcode-cache
file, nor a row of a folder the library has left — the folder watcher's loss and the file a start would open found
missing (since 2026-11-24), and
so does a look the readers gave up on if the folder answered after all (a
disk spinning up). The client diffs snapshots: a key
that appears or re-arms toasts once — so `since` is the condition's
ONSET, stable while it lasts: a producer that restamps it per run
re-raises the same toast on every run (the slice rows did, every few
seconds — `lb_slice_cycle.publish_status` keeps it now); the connect-time snapshot is
`initial` and paints state only (an unseen report aside), so a tab that
slept through a change wakes to the screens' states, never to a burst of
stale toasts. The tab remembers
each onset it has met (`notices._news`: sessionStorage, memory where it is
refused) — toasted, or painted by the connect-time snapshot — so a notice
that goes and comes back with the same `since` (a gap; a reload, while
sessionStorage keeps them) toasts no second time, and one a connect-time
snapshot carried never while the tab holds it (since 2026-10-19); a notice
the tab meets later with a `since` it does not hold toasts once, however
old. Wake the channel
with `NOTIFY sautium_notices` after changing a source.

What another app did to the audio output — took it, stopped it, had its
own track refused by HQPlayer, paused the renderer — is no notice (no row,
no trail) but an **event on the status** (`output_event`, since 2026-11-11):
`onOutputEvent` in `app-shell.js` tells an id the page has not met, once,
under one key (`player.other_app`), as a lasting toast with a Why? that
opens its sheet — on screen until its close or until the status says the
event no more (the node's own Play, since 2026-11-14; before it the toast
left after ten seconds and Now Playing kept a line). The status a connection
opens with carries `event_floor`, and an event with an id at or under it is
no news — the connect-time notices snapshot's rule, kept for an event that
leaves the status and comes back: a page opened later shows the player at
its spot and no message. The rule for when an event exists and how long the
status carries it lives in the backends (`docs/HQPLAYER_INTEGRATION.md`
§ "Output events"). The same block ("The output's words") says a failed
play's diagnosis and the output's passing conditions — HQPlayer's build, a
silence, a queue it takes again, a renderer being attached again — as
lasting toasts while the status says them. So is a queue that waits for its
output (`waiting`, since 2026-12-19, B-485): a play whose output did not
answer made its queue all the same, nothing playing, and "Queued, not
playing" stands under `player.output` — a refused command's key, so a Play
the output still does not take redraws it with that refusal's words — until
an output's first status, its close or its Audio output button. Now Playing
shows the deck at its start, stopped, and no line: the route's structured
503 (`output_down`) is silent in `reportPlaybackResult`. The node's own sound
card that went as it played (`output_event` of kind `gone`, since 2026-12-24,
B-600) is under the same key, in a refused command's own words
(`outputUnavailable`), with the events' rule: a page opened later says nothing.
A Play refused meanwhile, here or over a waiting queue, leaves its own toast in
the place, and that one goes by itself as any refusal's.

Whether an event the status carries is news is one question, `newsOnce()`: an
id above the connection's floor that the page has not met. The tracks an output
walked past are such an event too (`skipped`, `playback.base.WalkedPast`, since
2026-12-25, PLAY-MEND-2): said as an `error`, which a page tells whenever it
finds one, "… doesn't play here — skipped" came back after each lost link and on
a page opened during the next track. An `error` is a state's: a device that did
not open, no playback device.

`title` and `text` are HTML — escape anything user-controlled, exactly
as for the dialogs. A transport command (next, previous, volume) that went
through gets no toast: its feedback is the control's own pressed state. One
that did not is said by `reportPlaybackResult` — the output's refusal, or a
tap the browser held past the replay window while the page was in the
background ("‹Pause› came too late", since 2026-11-15).
