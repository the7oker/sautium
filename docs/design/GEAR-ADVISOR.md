# Gear Advisor — system analysis & upgrade strategy

Status: **Phases 2–5 built** — research worker (2026-07-12), deterministic
pair engine (`backend/gear_pairs.py`), upgrade advisor
(`backend/gear_advisor.py`) and the measurement-registry candidate pool
(`backend/gear_registry.py`), all reachable through `/api/profile/gear`,
`/gear/system` and `/gear/advisor` and through the `gear_*` assistant tools.
Remaining (§Roadmap 6–9): P2P sharing of researched facts, the refresh
policy, format chains in the pair engine and the exceptions to
transducers-first.
This document is the source of truth for the feature's stance, layers and
roadmap. The design was validated by a live end-to-end experiment before any
code was written (see §Experiment).

---

## Stance: evidentialism

The audiophile world is split into warring camps (objectivists: "SINAD is
truth", subjectivists: "ears over instruments"). Sautium joins neither. Every
claim gets a **weight proportional to the quality of evidence behind it** and
a **provenance label**:

- **Objectivist in method** — physics and audibility thresholds are the
  customs office every claim passes through. A claim that contradicts
  measurements gets flagged or dropped regardless of how many owners repeat it.
- **Subjectivist in subject** — aggregated owner experience is *data*, not
  noise: QC statistics, pair synergies, consensus on unmeasurable qualities
  (resolution, stage). Always attributed, always with sample size.
- **Agnostic in verdict** — the engine never says "better". It shows where the
  difference is measurable, whether it crosses an audibility threshold, what
  the community believes (and how the camps split), and what any of it means
  for *this user's* library. The decision stays with the owner.

Subjective claims fall into three baskets: **consistent with measurements** /
**beyond existing metrics** (admissible, labeled) / **contradicts physics**
(shown with skepticism or dropped). Never average the three voices into one
score — a single "8.7/10" is the one output both camps would rightly despise.

Key design rule from the experiment: **headline specs never rank sound.**
SINAD-ranking puts a $9 dongle above a NOS R2R flagship. Deterministic specs
answer *functional* questions only (power, impedance interaction, format
chains, noise floors); every measured delta is classified against
psychoacoustic thresholds ("below audibility" is a first-class verdict).

## The three data layers

1. **Deterministic facts** — specs and measurements (datasheets, ASR,
   GoldenSound, oratory1990/squig-class FR databases). Stored in `gear_specs`
   (EAV with `source_url` provenance). Pair compatibility is computed from
   this layer with **no LLM at runtime**.
2. **Community consensus** — praise/criticism terms, camps, pair synergies.
   Stored in `gear_sentiment_terms` + aggregate columns. Pair-level synergy is
   researched on demand and cached in `gear_pair_notes` (since 2026-07-13),
   never mass-scraped.
3. **User context** — the unfair advantage no forum has: sample-rate
   distribution of actual listening, genre profile (sub-bass share!), measured
   DR percentiles of the library, playback outputs in use. Turns generic specs
   into personal verdicts ("your 85.8% of listening is ≤48k", "your p90 DR of
   31.5 dB hits Susvara's 114 dB driver ceiling at avg ≥82 dB").

Source hierarchy is **category-dependent**: for electronics,
`datasheet > measurements > forums`; for headphones/IEMs the hierarchy is
**inverted** — community measurement databases beat manufacturer sheets
(Susvara's official sheet is four values; its measurement corpus is vast).
Measurement rigs (GRAS 43AG / 45CA / B&K 5128) must never be mixed silently.

## Data model (already in 001_initial.sql)

`gear_brands` / `gear_models` (research_state: queued → researching → cached |
failed) / `gear_spec_attributes` (canonical EAV catalog, UUID v5 from key,
`seeded` flag separates hand-curated from AI-proposed) / `gear_specs` /
`gear_technologies` (+ `gear_model_technologies`) / `gear_sentiment_terms` /
`user_gear` (own | want | sell | previously_owned, `public_gear` opt-in).
All ids are UUID v5 → P2P-mergeable across nodes.

## Research worker (Phase 2 — implemented)

`backend/gear_research_worker.py`. Event-driven per project rules:
`POST /api/profile/gear` NOTIFYs `gear_research` after inserting a queued
row; the worker holds a LISTEN connection (same pattern as the chat SSE
listener), drains the whole queue on wake-up, and re-queues orphaned
'researching' rows on startup. Idempotent: every write is upsert-shaped.

AI call, in preference order:

1. **Claude Code CLI** (`call_claude_code(..., tools=RESEARCH)`) — the
   built-in WebSearch and WebFetch and nothing else, subscription-billed, the
   same runner the AI assistant chat and ai_canon use. An explicit, empty MCP
   configuration: research needs the web, not the library, and never the
   user's own servers or connectors. The model's name rides in the system
   prompt, never in `-p`, where the CLI would read a file it names.
2. **Anthropic API** with the server-side `web_search` tool (pause_turn
   continuation loop, max 12 searches) when Claude Code is absent, when the
   owner made the Anthropic API the node's agent, or as the fallback for an
   answer without parseable JSON.

Neither road here — no Claude Code and no Anthropic key; Codex and the
other API providers research no gear — is a wait, not a failure (since
2026-12-23, ASSIST-1: every model added on such a node had read "Research
failed" at once): the row stays `queued`, `held()` says what it waits for
("Waits for Claude" on the chip, the whole line on the device's page and
in `gear_add_candidate`'s answer), and Claude Code's install or the key's save
wakes the drain (`assistant_changed`).

A lost subscription is never a reason to bill the API key instead. While
Claude Code is installed but signed out (`claude_code.auth`, the CLI's own
verdict: `claude auth status` plus every refused call) on a node whose agent
is not the API (`waits_for_claude`) the drain claims nothing and a refused
call puts its row back; the sign-in wakes the drain
(`claude_code.auth.on_change`), and meanwhile the rows read "Waits for
Claude sign-in" beside the `claude_code.signed_out` notice, with the
`ai_signin` guidance trail leading to the Sign in button (since
2026-10-09 — before, the dead sign-in looped as a 15-minute infra pause that
nobody saw). A usage limit, an overloaded or unreachable API reopen with
time, so those requeue and pause the drain for 15 minutes; a failure that
belongs to the model (max turns spent, a prompt too long, the wallclock)
ends `failed` with its Retry rather than holding the head of the queue.

The prompt is `gear_research_prompt.build_prompt()` — canonical-catalog
injection, reuse-or-propose attribute keys, citations required
(`source_url`), "omit rather than guess". Persistence enforces the same:
specs without `source_url` are skipped; unknown attribute keys without an
accompanying `new_attributes` definition are skipped; AI-proposed attributes
and technologies land with `seeded=FALSE` for later review.

One answer is one transaction (`_save_model`, since 2026-12-23): a number the
model worded ("~400") is left out and the rest is kept, a shape the tables
refuse fails its own model or pair, writes nothing of it and never stops the
queue. A drain the database cut off gives its claimed row back at the next
wake, not at the next start.

`failed` rows stay failed — research burns real tokens/time, so retry is a
deliberate user action (the Retry button on a failed model and Refresh on a
researched one, since 2026-07-13/15), never an automatic loop.

Cost/latency envelope per model: minutes, not seconds (a full manual run of
one model took 6–14 min with a deep multi-product prompt; the focused
single-model prompt runs shorter). This is why results are cached forever
(`researched_at`) and why P2P sharing of research results matters later.

## Deterministic pair engine (Phase 3 — implemented)

`backend/gear_pairs.py`. Pure computation over `gear_specs`, no LLM. Devices
decompose into port ROLES (a DAP is at once a headphone amp, a line source, a
USB DAC and a transport) and the engine emits a verdict for every electrically
meaningful (out-port, in-port) pair in the park — a MATRIX, deliberately not a
user-drawn chain. The threshold table IS the product:

- Output impedance vs load: 1/8 rule **against the impedance-curve minimum**,
  not the nominal (AM5LE: "26 Ω" nominal, measured min 14.3 Ω); computed FR
  interaction across the Z-swing, classified against ~1 dB midband threshold.
- SPL headroom: required voltage/power for ~110 dB peaks from sensitivity
  (prefer measured dB/V over datasheet dB/mW), against source capability;
  crest-factor check against the library's DR percentiles (layer 3).
- Gain staging: DAC output vs amp max input.
- Electrostatic domain check: bias voltage + connector = hard incompatibility
  with conventional amps (energizer required).

Verdict grammar: ✓ pass / ⚠ pass-with-caveat / ✗ conflict / ⌀ no data — each
with the numbers shown and a provenance tier per number
(DS datasheet / M measured / D derived / F forum).

Format chains and the DSD level-match warning are designed, not built
(Roadmap 8): the engine reads no DAC format fact today.

## Upgrade strategy (Phases 4/5 — implemented)

`backend/gear_advisor.py`, served by `GET /api/profile/gear/advisor`. The core
audiophile question: "how do I improve what I have for sane money." No merged
score, ever: a candidate card carries price, park compatibility from the pair
engine, community sentiment with its sample size, and which of the owner's own
listening axes the praised traits hit.

1. **Plateau diagnosis first.** Run the pair engine over every link; where the
   delta to best-in-budget is below audibility, say "plateau — money goes
   elsewhere". (The experiment's verdict for the reference rig: DAC and amp
   are measured plateaus; all budget flows to transducers.)
2. **Transducers-first** with deterministic exceptions: underpowered
   planar → amp first and hiss on sensitive IEMs → source first are
   designed, not built (Roadmap 9); a format wall → DAC once the pair engine
   has format chains (Roadmap 8).
3. **Genre-weighted frontier, not a ranking.** Budget slider → Pareto frontier
   of candidates; each card carries the three voices + "improves X% of your
   library, regresses Y%" computed from genre shares. Anti-recommendations
   (where NOT to spend) are first-class output.
4. Candidate sources, cheap-to-expensive funnel:
   - measurement registries (squig/crinacle DBs, ASR review index,
     oratory1990 list) — structured, cover cold start;
   - own P2P catalog (`gear_models` researched by any node) — grows into the
     primary source;
   - need-driven search (the diagnosed gap queries curves and sentiment
     terms, not "top-10" listicles);
   - co-ownership graph across nodes (`public_gear`) — collaborative
     filtering, network-effect source;
   - user wishlist (`status='want'`) — "check my candidate" mode;
   - (later) street/used prices — a tier of its own ($6k MSRP vs $4.1k street
     changes frontier position).
   Deterministic filters run before expensive research; only finalists get
   the full three-voice treatment. Undisclosed candidates stay visible as
   "not researched" — no silent truncation.

## Experiment (2026-07-12) — reference output

A manual end-to-end run of the whole pipeline on one real headphone system
(a streamer, a DAC, amplifiers, several headphones): six research agents in
parallel, the source hierarchy enforced, no bot-protection bypass, the pair
engine as a script, the report in the Sautium design system. The report is
not published.

Findings that define the quality bar:

- **Blind test passed**: the engine independently reproduced a conclusion the
  system's owner had reached before — a DAC measured top-class that was a
  *system downgrade for this chain* (its inputs and outputs did not match the
  rest of the chain, and the feed this chain gives it bypasses the stage its
  price pays for).
- The deterministic layer caught non-obvious numbers: an amplifier's output
  ceiling on the headphone it drives; a driver's excursion limit against the
  library's p90 dynamic range, which caps the usable average level; a stock
  pad's sub-bass fixed for free by another pad.
- The sentiment layer carried facts absent from any datasheet: a teardown
  verdict, a maker's quality-control lottery, a player's clipping into low
  impedance, a measured left/right mismatch (N=1).
- Context flipped verdicts: a forum thesis that a reference headphone
  disqualifies the flagships was measured true in the mids and measured false
  below 40 Hz for this library's sub-bass genres.
- Seven honest gaps were documented; one (an impedance curve) was closed later
  and the pair verdict recomputed — the lifecycle the worker must eventually
  support (`re-research when a previously unreachable source appears`).

Method limits to encode in the worker: SBAF is snippet-only (bot protection
respected), exact ASR SINAD figures live in dashboard images, some measurement
hosts are region-blocked, head-fi renders JS-only.

## UI surfaces (per INFORMATION-ARCHITECTURE)

- Trigger moment: "component added → analysis card arrives" (SSE push).
- System screen: chain rails with per-pair verdict rows (status stripe,
  mono+blue numbers, tier chips).
- A-vs-B compare: category-specific (headphones: overlaid FR from one rig,
  banded deltas vs audibility; electronics: functional unlocks + threshold
  verdicts + camp split) — designed, not built (2026-12-05: no screen or
  route compares two components).
- Upgrade path: budget slider → frontier cards.
- The experiment's report was the visual reference for all of these.

## Roadmap

1. ✅ Schema + catalog UI + research prompt (pre-existing).
2. ✅ Research worker (2026-07-12).
3. ✅ Pair engine computed on read from specs + thresholds table + System
   screen (`gear_pairs.system_analysis`, `GET /api/profile/gear/system`).
4. ✅ "Component added → card" trigger + AI entry point (`gear_advisor_report`,
   `gear_system_report`, `gear_add_candidate` assistant tools).
5. ✅ Upgrade advisor: plateau diagnosis + candidate axes + genre weighting,
   widened by the measurement-registry importer (`gear_registry.py`, AutoEq
   FR databases → band signatures, promoted to the catalog on 'want').
6. P2P: sync researched gear facts (same signing rails as audio analytics),
   co-ownership graph, pair-synergy cache sharing.
7. Refresh policy: re-research staleness (`researched_at` TTL per category),
   re-research on newly reachable sources. (Retry for `failed` and a manual
   refresh shipped 2026-07-13/15.)
8. Format chains in the pair engine — designed, not built:
   - max PCM/DSD per hop;
   - OS-dependent ceilings (native DSD512 Windows-only on some DACs vs a
     Linux NAA → DoP limit);
   - NOS-only DACs marking the upsampler as an architectural dependency;
   - documented level offsets (Cyan 2 DSD −6 dB) surfacing as A/B
     level-match warnings.

   It needs DAC facts the catalog does not hold yet — formats per input,
   NOS capability, a PCM/DSD level offset. `gear_pairs.py` gives a DAC a
   line-out role only.
9. The exceptions to transducers-first — designed, not built:
   - underpowered planar → amp first;
   - hiss on sensitive IEMs → source first.

   The advisor orders no spend today. An underpowered pair shows as the pair
   engine's SPL-headroom fail and leaves its amp `open` in the plateau
   diagnosis; no check compares a source's output noise with an IEM's
   sensitivity.
