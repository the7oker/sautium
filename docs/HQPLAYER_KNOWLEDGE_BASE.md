# HQPlayer — a reference for people

> **What this is.** What HQPlayer's modes, filters, modulators and rates are,
> the lists HQPlayer itself reports, and the advice that has a source: the
> HQPlayer manual, cited by version and section where it has one, and the
> author's dated public statements, attributed. What Sautium measured is
> marked as such, with its engine, and links [the HQPlayer
> atlas](https://sautium.net/hqplayer/atlas/) where the atlas publishes it.
> Nothing here ranks one setting above another, and nothing here is
> Sautium's own recommendation.
>
> **Which HQPlayer.** The lists are the names HQPlayer engine 6.2.3
> (HQPlayer Desktop 6.1.0) reports at runtime — `GetFilters` and
> `GetShapers`, in PCM mode and in SDM mode. Names, descriptions and ratio
> classes belong to a build: another HQPlayer may add, rename or drop names
> (see "Changes since the HQPlayer 5 manual"). HQPlayer's own description of
> each name is not copied here; "Reading the list" shows its form. Sautium
> reads the lists live from the running HQPlayer, and the assistant works
> from those live lists, not from this file.

---

## Changes since the HQPlayer 5 manual

From Signalyst's public release notes:

- **5.14 (July 2025):** the `poly-sinc-hb` filters became two-stage (`-2s`).
- **5.15 (September 2025):** the `poly-sinc-ext2` group was completed to
  mirror the Gaussian group (`-short`, `-medium`, `-long`, `-xl`, `-xla`,
  `-hires-lp`, `-hires-ip`, `-hires-mp`). `poly-sinc-ext3` is gone; its
  successor is `poly-sinc-ext2-xla`.
- **5.17 (March 2026):** the processing-speed factor (Status
  `process_speed`).
- **6.0.0 (May 2026):** an "extended set of source content cleanup filters"
  ([release note](https://signalyst.com/hqplayer-6-desktop-6-0-0-released/)).
- **6.1.0 (September 2026):** the `AHM5EC4B` and `AHM7EC4B` modulators, "to
  make most out of DSD1024+ output rates", and the modulator generation passed
  to control apps — the `Gen1`…`Gen8` in `GetShapers`
  ([release note](https://signalyst.com/hqplayer-6-desktop-6-1-0-released/)).

---

## Output modes

### 1. **[source]**
- Plays in the source format, no upsampling
- Adaptive sample-rate selection
- Minimal processing

### 2. **PCM**
- Resamples PCM, usually to higher sample rates
- Noise shaping and dithering

### 3. **SDM (DSD)**
- Conversion to DSD (Direct Stream Digital)
- **1-bit format** — every sample is a 0 or a 1
- Delta-sigma modulation

HQPlayer lists the output rates the current output offers (`GetRates`), so
the rates on offer depend on the output device and on HQPlayer's settings.

**What DSD is:**
- A **1-bit audio format**, unlike PCM (16/24/32-bit)
- Very high sample rates (megahertz instead of kilohertz)
- The signal is encoded through the **density** of ones (PDM — Pulse Density
  Modulation)
- More ones = higher amplitude, fewer ones = lower amplitude

**DSD rates are multiples of a base rate.** The number in the name is the
multiplier of 44.1 kHz, the CD rate: **DSDxxx = 44.1 kHz × xxx**. HQPlayer also
offers DSD rates of the 48 kHz family (48 kHz × 64 = 3.072 MHz, and so on)
when 48k-family DSD is enabled in its settings and the output takes them.

**DSD rates of the 44.1 kHz family:**
- **DSD64** = 44.1k × **64** = 2822400 Hz = 2.8224 MHz (base SACD rate)
- **DSD128** = 44.1k × **128** = 5644800 Hz = 5.6448 MHz
- **DSD256** = 44.1k × **256** = 11289600 Hz = 11.2896 MHz
- **DSD512** = 44.1k × **512** = 22579200 Hz = 22.5792 MHz
- **DSD1024** = 44.1k × **1024** = 45158400 Hz = 45.1584 MHz
- **DSD2048** = 44.1k × **2048** = 90316800 Hz = 90.3168 MHz

**Equivalent notations:**
- DSD256(1bit 11.2MHz) = 44.1k × 256 = 11289600 Hz = 11.2896 MHz
- DSD512(1bit 22.4MHz) = 44.1k × 512 = 22579200 Hz = 22.5792 MHz

**Worked example:**
```
DSD256 → 44100 × 256 = 11,289,600 Hz = 11.2896 MHz ≈ 11.2 MHz
```

**Note:** specifications often round (11.2 MHz instead of 11.2896 MHz); the
exact rate is the base rate × the multiplier.

---

## PCM settings

### Dither and noise shapers (PCM)

HQPlayer 6.2.3 lists ten in PCM mode (`GetShapers`), in this order:

`none` · `NS1` · `NS4` · `NS5` · `NS9` · `LNS15` · `RPDF` · `TPDF` · `Gauss1` · `shaped`

HQPlayer gives no description for them. The names read: `RPDF`, `TPDF` and
`Gauss1` are dither with a rectangular, triangular or Gaussian probability
density; `shaped` is shaped dither; `NS1`, `NS4`, `NS5`, `NS9` and `LNS15` are
noise shapers of the order in the name.

**The manual's notes** (HQPlayer Desktop manual 5.7.3):
- LNS15 is designed for 16x rates (705.6/768 kHz), and the manual advises
  against it below 8x rates.
- Noise shaping with NS9, NS5 or LNS15 at high output rates reduces the
  linearity errors of an R2R ladder.

Named in earlier references, **not listed by 6.2.3**: `LNS15 light`.

### DAC bits (R2R DACs)

The DAC bits setting is the word length HQPlayer dithers and noise-shapes to.

- **The manual** (5.7.3) gives 20 DAC bits for Holo Audio and Denafrips R2R
  DACs, together with high-rate noise shaping, to reduce the ladder's
  low-level nonlinearity.
- **Jussi Laako** (Roon › HQ Player,
  ["Which HQP Filter are you using? [2024]"](https://community.roonlabs.com/t/which-hqp-filter-are-you-using-2024/261032),
  17 January 2024, posts #11, #15 and #17): for a Denafrips Ares II (NOS,
  updated FPGA firmware) he "arrived at 19 bits giving best results" — DSD at
  the highest possible rate, or PCM with 19 DAC bits and LNS15.

The manual and the post differ for Denafrips; both are given here.

---

## SDM (DSD) settings

### Modulators

HQPlayer 6.2.3 lists 36 modulators in SDM mode (`GetShapers`). By family,
in HQPlayer's order:

- **DSD5:** `DSD5`, `DSD5v2`, `DSD5v2 256+fs`, `DSD5EC`.
- **ASDM5:** `ASDM5`, `ASDM5EC`, `ASDM5ECv2`, `ASDM5ECv3`, `ASDM5EC-ul`,
  `ASDM5EC-light`, `ASDM5EC-fast`, `ASDM5EC-super`, `ASDM5EC-ul 512+fs`,
  `ASDM5EC-light 512+fs`, `ASDM5EC-fast 512+fs`, `ASDM5EC-super 512+fs`.
- **DSD7:** `DSD7`, `DSD7 256+fs`.
- **ASDM7:** `ASDM7`, `ASDM7EC`, `ASDM7ECv2`, `ASDM7ECv3`, `ASDM7EC-ul`,
  `ASDM7EC-light`, `ASDM7EC-fast`, `ASDM7EC-super`, `ASDM7EC-ul 512+fs`,
  `ASDM7EC-light 512+fs`, `ASDM7EC-fast 512+fs`, `ASDM7EC-super 512+fs`.
- **AMSDM7:** `AMSDM7 512+fs`, `AMSDM7EC 512+fs`.
- **AHM:** `AHM5EC4B`, `AHM7EC4B`, `AHM5EC8B`, `AHM7EC8B`.

HQPlayer's description of a modulator is its generation, `Gen1`…`Gen8`
(since 6.1.0); "Reading the list" shows one.

The names read:
- `5` / `7` — the modulator's order;
- `ASDM` — adaptive;
- `EC` — extended compensation;
- `256+fs`, `512+fs` — the rate multiple the variant is named for;
- `AMSDM` — adaptive modulators the manual describes as pseudo-multi-bit;
- `AHM` — hybrid modulators. Signalyst's release notes place both AHM pairs
  at DSD1024+ output rates (the `8B` pair in 5.13, the `4B` pair in 6.1.0).

Named in earlier references, **not listed by 6.2.3**: `DSD7 512+fs`,
`ASDM7EC-super 1024+fs`, `AHM5EC5L`, `AHM7EC5L`.

**Advice with a source:**
- **ESS Sabre DACs:** 5th-order modulators — the manual (5.7.3).
- **Jussi Laako** (Roon › HQ Player, "HQPlayer Configuration Strategy for
  Various DACs", 19 June 2022,
  [#29](https://community.roonlabs.com/t/hqplayer-configuration-strategy-for-various-dacs/170467/29)):
  for ESS DACs, SDM at 44.1k × 256, with 48k-family DSD disabled unless the
  DAC actually supports it — a "common source for such noises".

### Integrators (SDM → SDM remodulation)

| Integrator | Audio bandwidth (re DSD64) | Description |
|------------|----------------------------|-------------|
| **IIR** | 50 kHz | Normal IIR |
| **IIR2** | 25 kHz | Minimizes residual noise |
| **IIR3** | 30 kHz | High-order IIR |
| **FIR** | - | Weighted FIR |
| **FIR2** | 50 kHz | Weighted FIR |
| **FIR-bl** | 24 kHz (cut 45 kHz) | Band-limiting |
| **FIR-bw** | 21.5 kHz (cut 30 kHz) | Brickwall |
| **CIC** | - | Cascade comb |

### SDM conversion

| Type | Purpose |
|------|---------|
| **wide** | Wide-bandwidth signal |
| **narrow** | Narrow bandwidth (piano) |
| **XFi** | Extreme fidelity medium |

**Default:** XFi

### DSD → PCM conversion

**Noise filters:**
- **standard**
- **low** — flat noise profile
- **high-order** — for high-order modulators
- **medium** — gentle, minimal out-of-band noise
- **brickwall** — lets no out-of-band noise through

**Conversion types:**
- **poly-short-lp** — linear-phase slow roll-off
- **poly-short-mp** — minimum-phase slow roll-off
- **poly-ext2** — extended frequency response
- **poly-gauss-long** — Gaussian, long
- **none** — no decimation (output = DSD rate)

---

## Filters / oversampling

### Structure
- **1x filters** — for source rates < 50 kHz (base rates)
- **Nx filters** — for everything above the 1x rates

### The list

HQPlayer 6.2.3 lists 67 filters in PCM mode and 77 in SDM mode — 84 names.
By family, in PCM mode's order; SDM mode's two-stage variants (`-2s`) and
`closed-form-16M` stand in their families. A name is in both modes' lists
unless marked.

- **No conversion:** `none`, PCM mode only.
- **IIR:** `IIR`, `IIR2`.
- **FIR:** `FIR`, `asymFIR`, `minphaseFIR`.
- **FFT:** `FFT`.
- **poly-sinc:** `poly-sinc-lp`, `poly-sinc-mp`, `poly-sinc-short-lp`,
  `poly-sinc-short-mp`, `poly-sinc-long-lp`, `poly-sinc-long-ip`,
  `poly-sinc-long-mp`. SDM mode only: `poly-sinc-lp-2s`, `poly-sinc-mp-2s`,
  `poly-sinc-short-lp-2s`, `poly-sinc-short-mp-2s`, `poly-sinc-long-lp-2s`,
  `poly-sinc-long-ip-2s`, `poly-sinc-long-mp-2s`.
- **poly-sinc-hb (half-band):** `poly-sinc-hb`. PCM mode only:
  `poly-sinc-hb-xs`, `poly-sinc-hb-s`, `poly-sinc-hb-m`, `poly-sinc-hb-l`.
  SDM mode only: `poly-sinc-hb-xs-2s`, `poly-sinc-hb-s-2s`,
  `poly-sinc-hb-m-2s`, `poly-sinc-hb-l-2s`, `poly-sinc-hb-2s`.
- **poly-sinc-ext, poly-sinc-ext2:** `poly-sinc-ext`, `poly-sinc-ext2`,
  `poly-sinc-ext2-short`, `poly-sinc-ext2-medium`, `poly-sinc-ext2-long`,
  `poly-sinc-ext2-xla`, `poly-sinc-ext2-xl`, `poly-sinc-ext2-hires-lp`,
  `poly-sinc-ext2-hires-ip`, `poly-sinc-ext2-hires-mp`.
- **poly-sinc-mqa/mp3:** `poly-sinc-mqa/mp3-lp`, `poly-sinc-mqa/mp3-mp`.
- **poly-sinc-xtr:** `poly-sinc-xtr-lp`, `poly-sinc-xtr-mp`,
  `poly-sinc-xtr-short-lp`, `poly-sinc-xtr-short-mp`. SDM mode only:
  `poly-sinc-xtr-lp-2s`, `poly-sinc-xtr-mp-2s`, `poly-sinc-xtr-short-lp-2s`,
  `poly-sinc-xtr-short-mp-2s`.
- **poly-sinc-gauss:** `poly-sinc-gauss-short`, `poly-sinc-gauss-medium`,
  `poly-sinc-gauss-long`, `poly-sinc-gauss-xla`, `poly-sinc-gauss-xl`,
  `poly-sinc-gauss-hires-lp`, `poly-sinc-gauss-hires-ip`,
  `poly-sinc-gauss-hires-mp`, `poly-sinc-gauss-halfband`,
  `poly-sinc-gauss-halfband-s`.
- **ASRC:** `ASRC`, PCM mode only.
- **polynomial:** `polynomial-1`, `polynomial-2`.
- **minringFIR:** `minringFIR-lp`, `minringFIR-mp`.
- **closed-form:** `closed-form`, `closed-form-fast`. PCM mode only:
  `closed-form-M`. SDM mode only: `closed-form-16M`.
- **sinc-S, sinc-M:** `sinc-S`, `sinc-M`, `sinc-Mx`, `sinc-MG`, `sinc-MGa`.
- **sinc-L:** `sinc-L`, `sinc-Ls`, `sinc-Lm`, `sinc-Ll`, `sinc-Lh`.
- **sinc-short … sinc-long-h:** `sinc-short`, `sinc-medium`, `sinc-long`,
  `sinc-long-h`.

### Reading the list

HQPlayer describes each filter in one line: Signalyst's rating, the
author's focus words when there are any, an arrow, and the ratio class. The
arrow belongs to the mode: `⥮` in PCM mode, `⥣` in SDM mode. A modulator's
description is its generation, `Gen1`…`Gen8`. Five lines as engine 6.2.3
reports them:

| Mode | Filter or modulator | HQPlayer's description |
|---|---|---|
| PCM | `poly-sinc-gauss-xla` | `5/5 transients, timbre, space ⥮ Any` |
| SDM | `poly-sinc-gauss-xla` | `5/5 transients, timbre, space ⥣ Any` |
| PCM | `sinc-M` | `4/5 space, timbre ⥮ 2^x up` |
| PCM | `IIR` | `2/5 ⥮ Int` |
| SDM | `ASDM7EC-super` (modulator) | `Gen7` |

The full list, a line for every name, is live: HQPlayer shows it, and
Sautium's HQPlayer screen reads it from the running HQPlayer — since
2026-10-17 the filter picker shows each filter's line read: the ratio class,
the focus words and the rating as a tag that says what the rating is (a line
in a shape the client does not read stays as HQPlayer gives it). The lines
are Signalyst's text, and this file does not reproduce them.

- **Signalyst's rating (n/5)** is Signalyst's technical rating relative to the
  other filters — **not a listening score**. It says nothing about what a
  listener will prefer on a given system.
- **Focus words** (transients, timbre, space) are the author's, as HQPlayer
  shows them — not a recommendation for a kind of music.
- **Ratio class**: what the description ends with — `Int`, `2ˣ` (HQPlayer
  writes `2^x`), `Any` or `1:1`. The manual's filter table has a Ratio column
  too (6.1, §4.6). In PCM mode HQPlayer writes `up` after some classes
  (`2^x up`); the manual does not explain it, and what HQPlayer did with such
  filters when Sautium measured it is under "Ratio class and rate
  families". The class can differ between modes: `poly-sinc-mqa/mp3-lp` is
  `Int up` in PCM mode and `Any` in SDM mode.
- Names ending in **`-2s`** are two-stage variants. 6.2.3 lists them in SDM
  mode only.
- **The manual's notes** (5.7.3): it advises against ASRC (heavy to compute)
  and against polynomial-1 and polynomial-2 (weak stop-band rejection).

### Ratio class and rate families

- **The families are arithmetic.** 44.1 kHz times a power of two gives
  88.2 … 705.6 kHz, 48 kHz times one gives 96 … 768 kHz, and no rate of one
  family is an integer multiple of a rate of the other: 48/44.1 is 160/147
  ("Base-rate families" below).
- **HQPlayer's descriptions in 6.2.3:**
  - `sinc-short`, `sinc-medium` and `sinc-long` are `Any up` in PCM mode and
    `Any` in SDM mode;
  - `sinc-long-h` is `Any`;
  - `sinc-S`, `sinc-M`, `sinc-Mx`, `sinc-MG`, `sinc-MGa`, `sinc-L`, `sinc-Ls`,
    `sinc-Lm`, `sinc-Ll`, `sinc-Lh` and the `closed-form` filters are `2ˣ up`
    in PCM mode and `2ˣ` in SDM mode;
  - `FFT` is `2ˣ`.

  Each filter's page in [the atlas](https://sautium.net/hqplayer/atlas/)
  prints its class, and [Any or 2^x](https://sautium.net/hqplayer/concepts/any-vs-2x/)
  shows filters HQPlayer played or refused across the rate families.
- **What `up` does, as measured.** Sautium played synthetic tracks through
  HQPlayer Desktop, engine 6.2.4, in PCM mode, each filter in both filter
  slots, the adaptive output rate off (2026-10-19):
  - [closed-form](https://sautium.net/hqplayer/filters/closed-form/)
    (`2ˣ up`), [sinc-medium](https://sautium.net/hqplayer/filters/sinc-medium/)
    (`Any up`) and [poly-sinc-ext2-short](https://sautium.net/hqplayer/filters/poly-sinc-ext2-short/)
    (`Int up`) played 1:1 (44.1, 88.2 and 352.8 kHz) and upward
    (44.1 → 88.2 kHz), and HQPlayer stopped them in every downward cell:
    88.2 → 44.1 kHz, 352.8 → 176.4 kHz, and a DSD64 track at 88.2 kHz —
    HQPlayer converted the DSD64 track to 176.4 kHz in PCM mode before the
    filter (its log: "Rate: 176400"), so the filter's source was above the
    output rate there too, and the same track played at 352.8 kHz. In plain
    terms: these filters are made for upsampling (interpolation), not for
    decimation.
  - [sinc-M](https://sautium.net/hqplayer/filters/sinc-m-mx/) (`2ˣ up`) is
    the exception to the stops: HQPlayer converted 352.8 → 176.4 kHz with it
    and never stopped it, though its description carries the same `up`.
    Whether it decimates cleanly was not measured.
  - [FFT](https://sautium.net/hqplayer/filters/fft/) (`2ˣ`) and
    [FIR](https://sautium.net/hqplayer/filters/fir/) (`Int`), without `up`,
    were refused at 1:1 at all three rates, and played every downward
    conversion; [poly-sinc-ext2](https://sautium.net/hqplayer/filters/poly-sinc-ext2/)
    (`Any`) played every one.
  - Not tried: the other 20 filters described `up`, sinc-Mx among them; the
    other `2ˣ` and `Int` filters at 1:1; downward ratios other than ½;
    conversions across the rate families, and the 48 kHz family at all; DSD
    above DSD64, and a DSD64 track at 176.4 kHz (1:1 from the rate it was
    converted to); SDM mode; CUDA; HQPlayer Embedded, Desktop on other
    operating systems, and other engines. Each cell ran once, but sinc-M's
    44.1 → 88.2 kHz three times.
  - Sautium's check before Play applies this as a rule of its own, naming
    engine 6.2.4, on an HQPlayer of engine 6 alone, and says "will stop"
    only of a filter measured stopping: under the source's rate, at any
    downward ratio, closed-form, sinc-medium and poly-sinc-ext2-short will
    stop, and a filter described `up` that was not tried may stop, sinc-Mx
    among them (the atlas compared it with sinc-M only into 705.6 and
    768 kHz); for a source of its family, sinc-M is said without a stop,
    across the families nothing of it; FFT and FIR stop at 1:1.
- **A rate combination HQPlayer refuses** is named in its log: "Requested
  filter not possible with this rate combination", the source rate over the
  output rate, then "stop" — or, after it has built the filter (sinc-medium
  above), "clHQPlayerEngine::Execute(): lInRate > lOutRate". The class is
  HQPlayer's description, and which combinations a filter takes is
  HQPlayer's to say: this file reads no rule into a class beyond what was
  measured; the check's rule above is Sautium's. The adaptive output rate
  lets HQPlayer pick the rate itself ("Adaptive output rate" below).

### Special filters

#### sinc-MGa vs sinc-MG
- **sinc-MG**: not apodizing, a variant of poly-sinc-gauss-xl
- **sinc-MGa**: APODIZING, a variant of poly-sinc-gauss-xla
- Both: extremely high attenuation

#### Length, measured into 705.6 and 768 kHz
Measured on engine 6.2.3 (the impulse response's non-zero samples, from
44.1 and 48 kHz at ×16 and from 88.2 and 96 kHz at ×8, each into 705.6 or
768 kHz):
- [**sinc-M and sinc-Mx**](https://sautium.net/hqplayer/filters/sinc-m-mx/)
  (one group in the atlas: the same output, bit for bit, in every
  comparison made, each into 705.6 or 768 kHz; not compared from 88.2 kHz,
  where their readings agree): about 0.80–0.82 million output samples —
  1158.8 ms at 705.6 kHz from 44.1 kHz, 1130.7 ms at 705.6 kHz from
  88.2 kHz.
- [**sinc-MG**](https://sautium.net/hqplayer/filters/sinc-mg/) and
  [**sinc-MGa**](https://sautium.net/hqplayer/filters/sinc-mga/): about
  0.58–0.60 million output samples — 851.3 ms at 705.6 kHz from 44.1 kHz,
  824.0 ms (sinc-MGa: 824.1 ms) from 88.2 kHz.

At ×8 they are about as long, in output samples, as at ×16 (2–3 % shorter):
into the same output rate, their length did not grow with the conversion
ratio from ×8 to ×16, the two ratios measured — "65536 × the conversion
ratio", which this file gave before, would double it. No length was
measured into another output rate. HQPlayer's log names sinc-M "sinc (1M
taps)" and sinc-Mx "sinc (constant time M)".

### Apodizing

HQPlayer's Apod counter flags errors it detects in the source. The manual
(5.7.3, §4.5) advises an apodizing filter at least when the counter goes
above 10 during a single track.

### Choosing

No filter, modulator or rate is the best in general, and this reference
recommends none. The author on choosing:

> "higher load doesn't necessarily mean better result… poly-sinc-ext2 and
> poly-sinc-gauss-long/poly-sinc-gauss-hires are just as good"
>
> "don't worry too much, focus more on what you like. Although if manual says
> 'not recommended' about some algorithm you can take a note about that."

— Jussi Laako, Roon › HQ Player, "Which HQP Filter are you using? [2024]",
16 January 2024,
[#9](https://community.roonlabs.com/t/which-hqp-filter-are-you-using-2024/261032/9).

---

## Sample rates

### PCM rates

| Rate (Hz) | Rate (MHz) | Multiplier | Description |
|-----------|------------|------------|-------------|
| 44100 | 0.0441 | 1x | CD standard (base) |
| 48000 | 0.048 | 1x | DAT standard (base) |
| 88200 | 0.0882 | 2x | 2x CD rate |
| 96000 | 0.096 | 2x | 2x DAT rate |
| 176400 | 0.1764 | 4x | 4x CD rate |
| 192000 | 0.192 | 4x | 4x DAT rate |
| 352800 | 0.3528 | 8x | 8x CD rate |
| 384000 | 0.384 | 8x | 8x DAT rate |
| 705600 | 0.7056 | 16x | 16x CD rate |
| 768000 | 0.768 | 16x | 16x DAT rate |
| 1536000 | 1.536 | 32x | 32x DAT (experimental) |
| 3072000 | 3.072 | 64x | 64x DAT (experimental) |
| 6144000 | 6.144 | 128x | 128x DAT (experimental) |
| 12288000 | 12.288 | 256x | 256x DAT (experimental) |

### DSD rates

| Rate (Hz) | Rate (MHz) | DSD name | Multiplier | Formula |
|-----------|------------|----------|------------|---------|
| 2822400 | 2.8224 | DSD64 | 64x | 44.1k × 64 |
| 5644800 | 5.6448 | DSD128 | 128x | 44.1k × 128 |
| 11289600 | 11.2896 | DSD256 | 256x | 44.1k × 256 |
| 22579200 | 22.5792 | DSD512 | 512x | 44.1k × 512 |
| 45158400 | 45.1584 | DSD1024 | 1024x | 44.1k × 1024 |
| 90316800 | 90.3168 | DSD2048 | 2048x | 44.1k × 2048 |

The 48 kHz family's DSD rates are 48k × the same multipliers (3.072 MHz,
6.144 MHz, …).

**Limits:**
- Not every DAC supports every rate
- HQPlayer lists what the current output offers (`GetRates`)
- Check your DAC's specifications

---

## Convolution engine

From the 6.2.0 manual, §2.10 and §6:

- **What it is for:** digital room correction filters, applied as impulse
  responses before resampling; the main screen's Convolution button bypasses
  it or turns it on during playback.
- **Impulse responses:** mono RIFF (WAV) files, one per channel; a channel
  left without one is not processed. An impulse response at a rate other
  than the source's is scaled to the source's rate, which can cost a lot of
  CPU/GPU with long responses; the manual's advice for all source material
  is extended-response filters at 352.8 kHz.
- **Algorithm:** overlap-add (less CPU, recommended) or overlap-save.
- **Gain:** HQPlayer estimates each response's gain ("IR gain") to help set
  "Gain compensation"; a positive compensation is applied as negative gain
  while convolution is off, so the two can be compared at one level.

---

## Matrix processing

From the 6.2.0 manual, §7:

- **What it is:** up to 128 virtual channels (pipelines), each taking a
  source channel, a gain (in dB, or linear — a negative factor inverts the
  phase, which allows M/S processing) and a processing chain, mixed into a
  logical output channel; several pipelines on one output channel are mixed
  together. A 5.1 mix-down to stereo is the manual's example.
- **Profiles:** saved by name and selectable remotely — what Sautium's
  matrix-profile picker and the assistant switch.
- **Process:** an impulse response (WAV) for convolution, a parametric EQ in
  Room EQ Wizard's text format, or plugin specifications, comma-separated.
  Sautium's `generate_eq_preset` writes the plugin text
  (`backend/eq_generator.py`): every kind it makes is one of the `iir`
  plugin's (§7.3), the syntax case-sensitive.
- **IIR to FIR:** parametric EQs converted to a convolution EQ — grayed, the
  original minimum phase kept; checked, linear phase, which adds pre-ringing
  the more the higher the EQ's Q and gain.
- **Post-processing** on the output mix: Bauer cross-feed for headphones,
  a volume-adaptive loudness control, and DAC-specific corrections.
- **Plugins** (§7.1–7.4): `delay` (in samples, seconds or metres), `iir`
  (biquad parametric EQ: low-/high-pass, band-pass, all-pass, notch, peak,
  shelves, a raw biquad) and `riaa` (the RIAA curve for vinyl, with an
  optional 20 Hz subsonic pole; an input rate of 96 kHz at least, 192 kHz or
  more advised).

The manual advises against running the simple convolution engine and the
matrix processor at once: convolution that matrix processing needs is set up
in the matrix.

---

## Adaptive output rate

A setting of HQPlayer's own (Settings, Output tab). The manual (6.1, §4.2)
gives it three states:

- **grayed** — HQPlayer picks the default rate or a lower one, by what the
  filter and the DAC can do;
- **checked** — HQPlayer picks a rate that is a multiple of the same base
  rate as the source;
- **not checked** — the chosen output rate is fixed.

While it is grayed or checked, and whenever the default output mode is
`[source]`, the rate chosen under "Sample rate" (PCM tab) only sets a default
and a ceiling (§4.4): the engine selects the rate as it plays, by the
rates available and what the filter converts. In PCM mode with the setting
not checked, the chosen rate is the static output rate.

---

## Control API mapping

### Commands available through the API

| API method | Controls |
|------------|----------|
| `SetMode` | PCM / SDM / [source] |
| `SetFilter` | Filter (1x and Nx) |
| `SetShaping` | Noise shaper (PCM) or modulator (SDM) |
| `SetRate` | Output sample rate |
| `GetModes` | List of available modes |
| `GetFilters` | List of every filter |
| `GetShapers` | List of shapers/modulators |
| `GetRates` | List of sample rates |

**Note:** the Set* commands take indices. The lists carry an index and a
name for each entry, and the indices differ between PCM and SDM mode, so a
name is resolved to its index in the current mode.

---

## Terminology

### Audio formats

**PCM (Pulse Code Modulation):**
- Multi-bit format (16-bit, 24-bit, 32-bit)
- Every sample is a number (an amplitude value)
- Sample rates: 44.1 kHz, 48 kHz, 96 kHz, 192 kHz, 384 kHz, 768 kHz
- Example: CD = 16-bit @ 44.1 kHz
- Example: hi-res = 24-bit @ 192 kHz

**DSD (Direct Stream Digital) / SDM (Sigma-Delta Modulation):**
- A **1-bit format** — every sample is a 0 or a 1
- Very high sample rates (megahertz)
- Audio is encoded through pulse density (PDM)
- The number in the name is the multiplier of 44.1 kHz: DSD64 = 44.1k × 64,
  DSD256 = 44.1k × 256; 48k-family DSD multiplies 48 kHz
- Example: DSD256 = 44.1k × 256 = 11.2896 MHz (1-bit)
- Example: DSD512 = 44.1k × 512 = 22.5792 MHz (1-bit)

**How to read a DSD format string:**
- `DSD256(1bit 11.2MHz)` means:
  - DSD**256** = a **44.1 kHz × 256** multiplier
  - Arithmetic: 44100 × 256 = 11,289,600 Hz
  - 1-bit = one bit per sample
  - 11.2MHz = an 11.2896 MHz sample rate (rounded in the specification)
  - Exact rate: **11289600 Hz**

**Computing DSD rates:**
```
Formula: DSDxxx = 44100 Hz × xxx (48k family: 48000 Hz × xxx)

Examples:
DSD64   = 44100 × 64   = 2,822,400 Hz  = 2.8224 MHz
DSD128  = 44100 × 128  = 5,644,800 Hz  = 5.6448 MHz
DSD256  = 44100 × 256  = 11,289,600 Hz = 11.2896 MHz ≈ 11.2 MHz
DSD512  = 44100 × 512  = 22,579,200 Hz = 22.5792 MHz ≈ 22.4 MHz
DSD1024 = 44100 × 1024 = 45,158,400 Hz = 45.1584 MHz ≈ 45.2 MHz
```

**When a DAC specification says:**
- `DSD256(1bit 11.2MHz)` → read it as **44.1k × 256 = 11289600 Hz**
- `DSD512(1bit 22.4MHz)` → read it as **44.1k × 512 = 22579200 Hz**
- Rounding to MHz is normal; the exact rate is the base rate × the multiplier

**Converting between formats:**
- PCM → DSD: delta-sigma modulation (needs a modulator)
- DSD → PCM: decimation (needs an integrator + noise filter)
- PCM → PCM: a rate conversion (needs a filter)
- DSD → DSD: remodulation (needs an integrator + modulator)

### Signal processing

- **Upsampling** = raising the sample rate
- **Decimation** = lowering the sample rate; HQPlayer's DSD → PCM conversion
  decimates a DSD track before the filter, which then converts from that rate
- **Oversampling** = the same as upsampling
- **Noise shaping** = moving quantization noise to higher frequencies (PCM)
- **Dithering** = adding noise to linearize (PCM)
- **Delta-sigma modulation** = converting PCM into 1-bit DSD
- **Apodizing** = removing pre-ringing artifacts from the source
- **Pre-ringing** = artifacts before a transient (typically from CD filters)
- **Post-ringing** = artifacts after a transient

### DAC types

- **R2R DAC** = resistor-ladder DAC (multibit, discrete)
  - Examples: Holo Audio, Denafrips, LAiV Harmony
  - What the manual and the author say about R2R DACs: "DAC bits (R2R
    DACs)" and "Dither and noise shapers (PCM)" above

- **ESS Sabre DAC** = delta-sigma DAC from ESS Technology
  - Examples: ES9038PRO, ES9028PRO, ES9018
  - What the manual and the author say about ESS DACs: "Modulators" above

- **Multi-element DAC** = a DAC with multiple converter elements

### Filter characteristics

- **Linear phase** (lp) = equal phase delay at all frequencies, symmetric ring
- **Minimum phase** (mp) = no pre-ring, all ringing after the transient
- **Intermediate phase** (ip) = between linear and minimum phase
- **Transients** = attacks, fast signal changes
- **Timbre** = tonal colour, harmonic structure
- **Space** = spatial character, stereo image, reverb tails

### Specific terms

- **EC** = Extended Compensation
- **Adaptive** (ASDM) = adapts to the signal in real time
- **Apod counter** = HQPlayer's count of the errors it detects in the source;
  the manual advises an apodizing filter at least when it goes above 10
  during a track
- **Half-band filter** (hb) = cutoff at half the Nyquist frequency
- **2-stage processing** (*-2s) = two stages: ≥8x upsampling, then the final
  filter

---

## Base-rate families (44.1k vs 48k)

Every sample rate derives from one of two base rates:
- **The 44.1 kHz family** — the CD standard: 44.1, 88.2, 176.4, 352.8,
  705.6 kHz, and DSD64 … DSD2048
- **The 48 kHz family** — the DAT/video standard: 48, 96, 192, 384, 768 kHz,
  and 48k-family DSD (48k × 64 = 3.072 MHz, …)

A rate belongs to the 44.1k family when it is a multiple of 44100, to the 48k
family when it is a multiple of 48000.

A mixed library — 44.1k CD rips beside 96k downloads — played at one fixed
output rate puts one family's tracks at a rate of the other family.
HQPlayer's description of each filter names its ratio class ("Ratio class
and rate families" above), and the adaptive output rate lets HQPlayer pick
the rate itself ("Adaptive output rate" above).

---

## Control API coverage

- **Output modes (3)**: [source], PCM, SDM (DSD)
- **Filters**: 67 in PCM mode and 77 in SDM mode on 6.2.3 (84 names), each
  with HQPlayer's own description
- **Modulators (36, SDM mode)** with HQPlayer's generation field, and **PCM
  dither and noise shapers (10)**
- **Sample rates**: what the current output offers (`GetRates`)

The assistant itself works from its prompt, the lists it reads live from
HQPlayer and, since 2026-10-20, six tools over HQPlayer's own facts and the
published atlas (`backend/hqp_assistant.py`) — not from this file.

What Sautium does with them: it picks no setting by itself, and nothing in
it ranks one setting above another. The assistant reads the live lists and
Sautium's measured facts, compares filters when asked, and sets a filter,
modulator, matrix profile or convolution at the person's word; it never
picks a filter by the genre of what plays (`backend/assistant_prompt.py`).
Favourite filters are the person's own list on the HQPlayer screen. What a
host keeps up with is measured, not predicted: the Benchmark on the
HQPlayer screen (`HQPLAYER_INTEGRATION.md`, "DSP load").

---

## Sources

- **HQPlayer Desktop user manuals** — Signalyst's copyrighted documents,
  not redistributed in this repository (linked, never vendored); each ships
  with its HQPlayer Desktop installation, and Signalyst's site is
  https://www.signalyst.com/. Read for this file (as of 2026-12-05):
  - the Desktop 5 manual 5.16.0 (63 pages), from which this file was first
    compiled, and 5.7.3, the version of every section cited "(5.7.3)"
    above;
  - the Desktop 6 manual: 6.0.0 (65 pages) when the manuals were first
    listed here, 6.1 for the sections cited "(6.1, §…)" above (§4.2
    Outputs, §4.4 PCM, §4.6 Filter / Oversampling selection), checked again
    on 2026-12-05 against 6.2.0 (64 pages), where those sections keep their
    numbers and say the same;
  - the 6.2.0 manual's §6 (Convolution engine) and §7 (Matrix processing),
    the source of those two sections above (2026-12-05).

  The manual is paraphrased with its version and section, never quoted at
  length. HQPlayer's own line for each filter and modulator is Signalyst's
  text too: it is read live from the running HQPlayer (Sautium shows each
  filter's), and this file quotes a few lines only, to show how one reads.
- **Signalyst's release notes**: 5.13 – 6.1.0 (signalyst.com)
- **HQPlayer engine 6.2.3's runtime lists**: `GetFilters`, `GetShapers`, in
  PCM and SDM mode
- **Jussi Laako's posts** on Roon › HQ Player, as dated and linked above
- **SDK**: HQPlayer Control SDK (hqp-control, Signalyst)
- **Sautium's measurements**: the filters' and modulators' properties on
  engine 6.2.3, published as [the HQPlayer atlas](https://sautium.net/hqplayer/atlas/)
  with [its method](https://sautium.net/hqplayer/atlas/method/); what `up`
  does, measured on engine 6.2.4 (2026-10-19), as described above

### The other HQPlayer documents

They are for people, as this one is; the assistant loads none of them (it
works from its prompt, `backend/assistant_prompt.py`, and the lists it reads
live). Read them in this order:

1. [`HQPLAYER_QUICKSTART.md`](../HQPLAYER_QUICKSTART.md) — setting HQPlayer
   up as Sautium's output: Desktop on this computer, on a Linux node, an
   Embedded box; the firewall; when it is not found.
2. This file — what the modes, filters, modulators and rates are, and the
   advice that has a source.
3. [`HQPLAYER_INTEGRATION.md`](HQPLAYER_INTEGRATION.md) — how Sautium drives
   HQPlayer: the client and its one link per HQPlayer, playback and the
   queue's mirror, where files come from, the HQPlayer's own library,
   diagnostics, the benchmark and Compare by ear; which protocol additions
   of HQPlayer 6 it uses ("SDK Version", "Additions of recent builds").
4. The manual, for what HQPlayer itself does.

### Keeping this file current

When a new HQPlayer version appears: note the manual version read and the
sections it changed under Sources, check the lists and the advice here
against it, and add what the control protocol gained to
`HQPLAYER_INTEGRATION.md`.

---

**Last updated:** 2026-12-05
**HQPlayer version:** the lists are engine 6.2.3's (HQPlayer Desktop 6.1.0);
a running HQPlayer's own lists are read live
**Status:** a reference for people; it ranks nothing
