# HQPlayer Desktop manuals

The official user manuals are Signalyst's copyrighted documents and are not
redistributed in this repository. Get them from the vendor:

- **HQPlayer Desktop 5** — User Manual, version 5.16.0 (63 pages). Ships with
  the HQPlayer Desktop 5 installation; Signalyst: https://www.signalyst.com/
- **HQPlayer Desktop 6** — User Manual, version 6.0.0 (65 pages). Ships with
  the HQPlayer Desktop 6 installation; same source.

What Sautium keeps in-tree is its own, independently written material:

- `HQPLAYER_KNOWLEDGE_BASE.md` — a structured reference for people (filters,
  modulators, shapers, rates): the names HQPlayer 6.2.3 lists at runtime, by
  family, and the manual's and the author's advice, attributed — it ranks
  nothing. The assistant reads the live lists from HQPlayer, not this file.
  The manual is paraphrased with its version and section, never quoted.
  HQPlayer's own line for each filter and modulator is Signalyst's text too:
  it is read live from the running HQPlayer (Sautium shows each filter's),
  and the file quotes a few lines only, to show how one reads.
- `HQPLAYER_INTEGRATION.md` — the control protocol as Sautium uses it.
- `../HQPLAYER_QUICKSTART.md`, `../DSP_CONTROLS_SUMMARY.md`.

Version notes that matter to Sautium:

- The control protocol of HQPlayer 6 is 5's with additions, so one client
  implementation talks to either; of what 6 added (the two SDKs' control
  interfaces compared, 5.29.2 → 6.0.1) the node sends only
  `<LibraryGetHash/>`, never to a 5 (`HQPLAYER_INTEGRATION.md`, "SDK Version").
- Two fields of recent builds — a per-filter description (HQPlayer 6) and
  `process_speed` in Status (since 5.17.0) — that Sautium uses when present
  and degrades without (`HQPLAYER_INTEGRATION.md`, "Additions of recent
  builds"); `process_speed` is what the DSP load measurements are made of.
- HQPlayer Embedded 6 speaks the same protocol (verified 2026-09-27, engine
  6.2.3); its library is configured and scanned in its own web interface.
