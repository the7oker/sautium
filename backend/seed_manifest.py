"""The curator's word on the seed: seed/manifest_v1.json, the picks a bundle
is made of. The master alone reads it, in two places that must agree: its
discography run, which writes each pick's tracklist (discography), and the
exporter, which ships it (seed_export).

A pick is found by its `artist` and `title`, which reproduce its album's id
(uuid_utils.album_uuid). What a pick may state besides (since 2026-12-26,
SEED-V5-2):
  - `release`: the MusicBrainz release whose tracklist the pick is. It speaks
    of the pick alone, never of a copy the owner has. Without one the pick's
    edition is the one most like its copy, else the group's most usual
    (discography._pick_order).
  - `description`: {summary, content}, shipped in place of the master's
    'curated' row — the way a new pick gets its words, which no screen writes.
  - `analysis_waiver`: it ships although a track of it lacks this release's
    analysis; `comment` says why for each.
A rank is never given to another album: a node that holds an earlier seed
keeps that seed's picks, and seed_picks.rank is unique.
"""

import json
from pathlib import Path

from uuid_utils import album_uuid

PATH = Path(__file__).resolve().parent / "seed" / "manifest_v1.json"


def load() -> dict:
    return json.loads(PATH.read_text(encoding="utf-8"))


def releases() -> dict[str, str]:
    """{album id: the release its pick names}, of the picks that name one."""
    return {str(album_uuid(p["title"], p["artist"])): p["release"] for p in load()["picks"] if p.get("release")}
