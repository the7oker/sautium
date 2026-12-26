"""Build the cold-start seed bundle from the master DB.

Master-only CLI. The curated picks (backend/seed/manifest_v1.json, read by
seed_manifest) are resolved to their minted rows through uuid_utils — never
through SQL normalization, which cannot reproduce the identity rule's
punctuation folding — and exported as <seed_dir>/seed_v{N}.json.gz for every
node's first-start import (backend/seed_import.py). The bundle version moves
with its content: v2 (2026-09-18) shipped seals made under audio payload v3, v3
(2026-09-19) dropped the Last.fm layer, v4 (2026-11-10) the records of a
version per kind — features v4, the instruments a v1 record of their own —
exported after the master's re-seal is stamped; v5 (the constant bumped
2026-12-05, SEED-V5-1, ahead of its build on the master) states the record
version of each analysis category and the matcher version it was built
under (`record_versions`, `matcher_version`); its bindings are
track_mbid v3, its albums and tracklists unsealed MusicBrainz rows, each
pick's tracklist MusicBrainz's whole (CARRY-BY-ID-1). The importer reads
backend/seed/bundle.json alone, never this constant: a tree whose exporter makes v{N} imports the bundle bundle.json
names until the build's bundle.json is committed (docs/RELEASING.md § "The
seed bundle").

The bundle never enters the tree (17 MB per version, for ever, in every
clone): it is published as the asset of the GitHub release `seed-v{N}` by
scripts/seed-publish.sh, and what the tree carries is backend/seed/
bundle.json — version, URL, sha256, size — read by the importer, which
downloads and checks the file on a node's first start. This writes that
digest beside the bundle, in <seed_dir>: a Docker node reads its code
read-only (PI-NODE-2A), and the publish script, on the host, copies the
digest into the tree once the published file matches it.

The bundle has two halves. The structural half (albums, tracklists,
artists, descriptions, picks) has no P2P wire representation — the v3
structural transport is deleted — so plain row dumps travel here, with no
seal (since CARRY-BY-ID-1: MusicBrainz's rows, which nothing verified).
The analysis half (segments, audio features, instruments,
track↔recording bindings) is the VERBATIM output of the pull
handlers in desktop/p2p/sync_queries.py, so the importer replays it
through the ordinary verify-and-import gate with zero format drift.
Nothing Last.fm answered ships — bios, tags, similars are node-local since
2026-09-19 (Last.fm's API terms do not allow redistribution); a fresh
node's own background enrichment fetches them for the seed's artists as
for any other.

Reliability over coverage: a pick with any integrity gap — a slot without
a catalog length, a tracklist with position gaps (a partial mint), no
tracklist, a tracklist that is not the release's the manifest names, no cover,
no description, unsealed track bindings of its own (the notary behind),
analysis unsealed, missing, withheld from serving (withheld_records; the
coverage reads what the bundle would carry) or, for the key and tempo, of an
older method than this release's (since 2026-12-26: a stream's record of
before stood for a track whose file the pass had not reached) — is EXCLUDED
from the bundle and named in the output, never shipped half-right. The exit
status is 1 while anything is excluded, so the bundle is complete only when
the run ends with 0. The one curatorial exception is explicit in the
manifest: `analysis_waiver` ships a pick whose track(s) have no sealed
analysis of this release's method — the album still streams whole; radio and
similarity lack that track, or hold an older record of it.

A pick's tracklist is written by its artist's discography run, which comes
by itself within a month and which no copy's arrival wakes: --derive runs it
now for every pick.

Deterministic output: rows sorted by primary key, canonical JSON, gzip
mtime=0 — re-exporting unchanged data is byte-identical and makes no git
churn.

Run inside the master's backend container, then publish from the checkout
that commits — never the master's release checkout, whose update refuses a
tree with local changes (docs/RELEASING.md § "The seed bundle"):
    docker exec -u agent sautium-backend python seed_export.py --derive   # the picks' tracklists, now
    docker exec -u agent sautium-backend python seed_export.py --report   # coverage only
    docker exec -u agent sautium-backend python seed_export.py            # export
    SEED_DIR=<a copy of the master's data/seed> scripts/seed-publish.sh   # release asset + backend/seed/bundle.json
    git commit backend/seed/bundle.json
"""

import argparse
import gzip
import hashlib
import json
import sys
from pathlib import Path

import psycopg2
import psycopg2.extras

import seed_manifest
from config import settings
from desktop.p2p import record_sig as rs, sync_queries as sq
from caa import CAA_FRONT_URL as _CAA_FRONT_URL
from canon.occurrence import folded
from seed_import import RECORD_VERSIONS
from uuid_utils import IDENTITY_RULE, album_uuid, artist_uuid

BUNDLE_INFO_PATH = Path(settings.seed_dir) / "bundle.json"

BUNDLE_FORMAT = "sautium-seed"
CURATED = "curated"     # album_descriptions.source of the curator's words
BUNDLE_VERSION = 5
BUNDLE_PATH = Path(settings.seed_dir) / f"seed_v{BUNDLE_VERSION}.json.gz"
RELEASE_URL = ("https://github.com/the7oker/sautium/releases/download/"
               f"seed-v{BUNDLE_VERSION}/{BUNDLE_PATH.name}")


def _resolve_picks(conn, manifest: dict) -> list[dict]:
    picks = []
    for entry in manifest["picks"]:
        aid = str(album_uuid(entry["title"], entry["artist"]))
        row = sq.db_query(
            conn,
            # an AI-given group leaves as none (structural_sections)
            f"""SELECT id::text AS id, title, cover_url,
                      CASE WHEN mb_match_confidence IS DISTINCT FROM 'ai' THEN musicbrainz_id::text END AS mbid,
                      EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = albums.id) AS owned,
                      {sq.AI_MINTED.format(a="albums")} AS ai_minted
               FROM albums WHERE id = %s::uuid""",
            [aid],
        )
        picks.append({
            "rank": entry["rank"],
            "tier": entry["tier"],
            "artist": entry["artist"],
            "title": entry["title"],
            "analysis_waiver": bool(entry.get("analysis_waiver")),
            "release": entry.get("release"),
            "description": entry.get("description"),
            "album_id": aid,
            "artist_id": str(artist_uuid(entry["artist"])),
            "owned_on_master": bool(row and row[0]["owned"]),
            "_found": bool(row),
            "_row": row[0] if row else None,
        })
    return picks


def derive(conn, picks: list[dict]) -> int:
    """--derive: the manifest's picks are this master's, and each one's artist
    has his discography run, which writes the pick's tracklist — the release
    the manifest names, else the edition of its copy
    (discography._derive_shelf). The run reads seed_picks, which a seed's
    import alone wrote: a pick new to the manifest is in no seed yet. Nothing
    is written where the tracklists stand. 1 while an artist waits for MusicBrainz's answers (his
    run comes by itself when they are here) or cannot be run."""
    from discography import sync_artist_discography
    from p2p_identity import _recorded_signing_key
    from desktop.p2p import master_node
    if not master_node.decide(_recorded_signing_key()):
        print("only the master derives the picks' tracklists: any other node takes them from the seed")
        return 1
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur, "INSERT INTO seed_picks (album_id, tier, rank) VALUES %s ON CONFLICT DO NOTHING",
            [(p["album_id"], p["tier"], p["rank"]) for p in picks if p["_found"]], template="(%s::uuid, %s, %s)")
    conn.commit()
    written, left = 0, []
    for artist_id, name in sorted({(p["artist_id"], p["artist"]) for p in picks}, key=lambda a: a[1]):
        run = sync_artist_discography(artist_id, name)
        written += run["picks"]
        if run["status"] != "success":
            left.append(f"{name}: {run['status']}")
    print(f"{written} tracklist(s) written")
    for line in left:
        print(f"NOT RUN  {line}")
    return 1 if left else 0


def _edition_gap(p: dict, slots: list[tuple]) -> str | None:
    """What stands between a pick's slots and the tracklist of the release
    the manifest names for it, None for nothing."""
    import mb_answers
    from canon import confirm
    from discography import named_edition
    rel = named_edition(p["_row"]["mbid"], p["release"],
                        mb_answers.Asks(None, None, mb_answers.PRIORITY_CHECK))
    if rel is confirm.WAIT:
        return (f"MusicBrainz's answer for the release the manifest names, {p['release']}, "
                "is not here yet — run --derive")
    if not rel:
        return (f"the manifest names the release {p['release']}, which MusicBrainz's data here does not "
                "hold as a fully timed release of the album's group")
    places = [(t["disc"], t["position"], t["recording_mbid"], t["length_ms"]) for t in rel["tracks"]]
    if sorted(places) != sorted(slots):
        return f"its tracklist is not the release's the manifest names, {p['release']} — run --derive"
    return None


def _analysis_gaps(conn, album_id: str) -> dict:
    """{kind: what is said of it, "" for none} — the slots of an album whose
    track the bundle would carry no record of that kind for, and as `method`
    those whose key and tempo are of an older method than this release's.
    Read off the very envelopes the bundle is made of (envelope_chunks), never
    off a rule of its own: a record the owner withheld from serving is left
    out of both, and is named, since the row is here and sealed."""
    slots = [r["id"] for r in sq.db_query(
        conn, "SELECT track_id::text AS id FROM album_tracks WHERE album_id = %s::uuid", [album_id])]
    carried = {kind: set() for kind in ("segments", "audio_features", "instruments")}
    older = set()
    for category, envelope in envelope_chunks(conn, sorted(set(slots))):
        if category in carried:
            carried[category].update(i["track_uuid"] for i in envelope["items"])
        if category == "audio_features":
            older.update(i["track_uuid"] for i in envelope["items"]
                         if i["analysis_version"] < rs.FEATURES_ANALYSIS_VERSION)
    withheld = {(r["id"], r["kind"]) for r in sq.db_query(
        conn, """SELECT track_id::text AS id, kind::text AS kind FROM withheld_records
                  WHERE track_id = ANY(%s::uuid[])""", [slots])}
    said = {}
    for kind, tracks in carried.items():
        missing = [t for t in slots if t not in tracks]
        stopped = sum((t, kind) in withheld for t in missing)
        said[kind] = (f"{len(missing)}/{len(slots)} tracks without sealed {kind}"
                      + (f", {stopped} of them withheld from serving" if stopped else "")
                      ) if missing else ""
    behind = sum(t in older for t in slots)
    said["method"] = (f"{behind}/{len(slots)} tracks whose key and tempo are of an older method than "
                      f"{rs.FEATURES_ANALYSIS_VERSION}") if behind else ""
    return said


def _coverage(conn, picks: list[dict]) -> tuple[list[str], list[str], list[dict]]:
    """Per-pick integrity against the export gate. Every gap lands in the
    pick's `_problems` (the export excludes such picks) and in the returned
    fatal list. Returns (fatal, warns, report)."""
    fatal, warns, report = [], [], []
    for p in picks:
        label = f"#{p['rank']:>2} {p['artist']} — {p['title']}"
        r = {"label": label}
        report.append(r)
        fatal_before = len(fatal)
        p["_problems"] = []
        if not p["_found"]:
            r["status"] = "MISSING ALBUM"
            fatal.append(f"{label}: no albums row for {p['album_id']} — "
                         "manifest artist/title does not reproduce the minted uuid")
            p["_problems"].append("missing album")
            continue

        row = p["_row"]
        if row["ai_minted"]:
            fatal.append(f"{label}: minted off its artist's MBID the AI canon gave, "
                         "which never travels (B-433)")
        if not row["mbid"]:
            fatal.append(f"{label}: albums.musicbrainz_id is NULL")
        if not row["cover_url"] and not row["mbid"]:
            # An owned album keeps its art in local files and has no
            # cover_url; on a user node every pick is a phantom, so the
            # export gives it the Cover Art Archive front by release group —
            # exactly what the mint gives a phantom. Only a pick with
            # neither is art-less.
            fatal.append(f"{label}: no cover_url and no release group to derive "
                         "the Cover Art Archive front from")

        desc = p.get("description") or sq.db_query(
            conn, "SELECT 1 AS x FROM album_descriptions WHERE album_id = %s::uuid",
            [p["album_id"]])
        if not desc:
            fatal.append(f"{label}: no description, neither the manifest's nor an album_descriptions row")

        if p.get("release") and row["mbid"]:
            gap = _edition_gap(p, [
                (s["disc"], s["position"], s["rec"], s["length_ms"]) for s in sq.db_query(
                    conn, """SELECT disc, position, recording_mbid::text AS rec, length_ms
                               FROM album_tracks WHERE album_id = %s::uuid""", [p["album_id"]])])
            if gap:
                fatal.append(f"{label}: {gap}")

        slots = sq.db_query(
            conn,
            """SELECT COUNT(*) AS n,
                      COUNT(*) FILTER (WHERE length_ms IS NULL) AS untimed,
                      COALESCE(SUM(d.gaps), 0) AS gaps
               FROM album_tracks at2
               LEFT JOIN (SELECT album_id, disc, MAX(position) - COUNT(*) AS gaps
                          FROM album_tracks WHERE album_id = %(aid)s::uuid
                          GROUP BY album_id, disc) d ON d.album_id = at2.album_id AND d.disc = at2.disc
               WHERE at2.album_id = %(aid)s::uuid""",
            {"aid": p["album_id"]})[0]
        if not slots["n"]:
            fatal.append(f"{label}: empty tracklist (no album_tracks rows)")
        if slots["untimed"]:
            fatal.append(f"{label}: {slots['untimed']}/{slots['n']} slots without "
                         "length_ms — streaming resolve has nothing to hold a hit to")
        if slots["gaps"]:
            fatal.append(f"{label}: tracklist has position gaps (a partial mint) — "
                         "rows the listener would be offered that resolve nothing")
        # A slot's title is its track's, which a copy's file names
        # (canon.occurrence.file_identity) — a store's suffix or a tag's own
        # spelling ships as it stands; said, never a gate (COPY-SLOTS-1).
        printed = sq.db_query(
            conn,
            """SELECT at2.disc, at2.position, t.title,
                      array_agg(DISTINCT mt.name ORDER BY mt.name)
                          FILTER (WHERE mt.name IS NOT NULL) AS prints
               FROM album_tracks at2
               JOIN tracks t ON t.id = at2.track_id
               JOIN albums al ON al.id = at2.album_id
               LEFT JOIN mb_recording r ON r.gid = at2.recording_mbid
               LEFT JOIN mb_track mt ON mt.recording = r.id AND EXISTS (
                   SELECT 1 FROM mb_medium md
                     JOIN mb_release rl ON rl.id = md.release
                     JOIN mb_release_group g ON g.id = rl.release_group
                    WHERE md.id = mt.medium AND g.gid = al.musicbrainz_id)
               WHERE at2.album_id = %s::uuid
               GROUP BY 1, 2, 3 ORDER BY 1, 2""",
            [p["album_id"]])
        unlike = [s for s in printed
                  if s["prints"] and folded(s["title"]) not in {folded(x) for x in s["prints"]}]
        if unlike:
            eg = "; ".join(f"{s['disc']}/{s['position']} '{s['title']}' (MusicBrainz '{s['prints'][0]}')"
                           for s in unlike[:2])
            warns.append(f"{label}: {len(unlike)}/{len(printed)} slot titles differ from "
                         f"MusicBrainz's print beyond the fold, e.g. {eg} (informational)")
        waivable = warns if p["analysis_waiver"] else fatal
        waived = " (waived)" if p["analysis_waiver"] else ""
        unshipped = _analysis_gaps(conn, p["album_id"])
        if unshipped["segments"]:
            waivable.append(f"{label}: {unshipped['segments']}{waived}")
        if unshipped["audio_features"]:
            waivable.append(f"{label}: {unshipped['audio_features']}{waived}")
        if unshipped["method"]:
            waivable.append(f"{label}: {unshipped['method']}{waived}")
        # The instruments are no pick's requirement: a track the master's
        # instrument pass has not reached ships without them, said.
        if unshipped["instruments"]:
            warns.append(f"{label}: {unshipped['instruments']} (informational)")

        # Nor is a binding (a track the matcher bound to no recording has
        # none), but one the master holds unsealed would be left out of the
        # bundle unsaid: its own, the notary behind it — the export waits —,
        # or an imported one whose seal a move shed, which no notary here
        # makes again.
        bindings = sq.db_query(
            conn,
            """SELECT COUNT(*) AS n,
                      COUNT(*) FILTER (WHERE NOT imported AND (signature IS NULL OR batch_root IS NULL))
                          AS own_unsealed,
                      COUNT(*) FILTER (WHERE imported AND (signature IS NULL OR batch_root IS NULL))
                          AS shed
               FROM track_mbids
               WHERE track_id IN (SELECT track_id FROM album_tracks WHERE album_id = %s::uuid)""",
            [p["album_id"]])[0]
        if bindings["own_unsealed"]:
            fatal.append(f"{label}: {bindings['own_unsealed']}/{bindings['n']} track bindings "
                         "unsealed — run sign_audio on the master first")
        if bindings["shed"]:
            warns.append(f"{label}: {bindings['shed']}/{bindings['n']} imported track bindings "
                         "whose seal was shed — not shipped (informational)")

        gaps = len(fatal) - fatal_before
        p["_problems"].extend(fatal[fatal_before:])
        r["status"] = f"EXCLUDED ({gaps})" if gaps else "ok"
        r["tracks"] = slots["n"]
    return fatal, warns, report


def collect_ids(conn, album_ids: list[str], copies: bool = False) -> tuple[list[str], list[str]]:
    """(track_ids, artist_ids) referenced by the albums, sorted: their
    tracklists' tracks, and with `copies` their copies' files' tracks too
    (the share export: an owned album's analysis is its files' tracks', with
    or without MusicBrainz's places; the seed ships the picks' tracklists).
    Never an artist a file's own tag alone names on them: a guest's credit
    from a tag or a title is this node's (track_artists.source, B-539)."""
    tracks = sq.db_query(
        conn,
        """SELECT track_id::text AS id FROM album_tracks
           WHERE album_id = ANY(%(albums)s::uuid[])
           UNION
           SELECT mf.track_id::text FROM album_variants av
             JOIN owned_files mf ON mf.album_variant_id = av.id
            WHERE %(copies)s AND av.album_id = ANY(%(albums)s::uuid[])
           ORDER BY 1""",
        {"albums": album_ids, "copies": copies})
    track_ids = [r["id"] for r in tracks]
    artists = sq.db_query(
        conn,
        """SELECT DISTINCT artist_id::text AS id FROM (
               SELECT artist_id FROM album_artists WHERE album_id = ANY(%(albums)s::uuid[])
               UNION
               SELECT artist_id FROM track_artists
                WHERE track_id = ANY(%(tracks)s::uuid[]) AND source IS DISTINCT FROM 'tag'
           ) u ORDER BY 1""",
        {"albums": album_ids, "tracks": track_ids})
    return track_ids, [r["id"] for r in artists]


def structural_sections(conn, album_ids: list[str], track_ids: list[str],
                        artist_ids: list[str], *, picks: list[dict] = None):
    """Yield (section, rows) — the structural half in FK order, unsealed:
    MusicBrainz's albums and places, which no node attests (CARRY-BY-ID-1;
    seed v4 carried the master's seals on them, which nothing verified).
    Shared by the seed bundle (a dict of all of it) and the share export
    (one line per chunk, backend/share.py)."""
    q = sq.db_query
    caa_pre, caa_suf = _CAA_FRONT_URL.split("{rg}")
    # A group the AI canon's album tier gave is this node's judgment, never
    # MusicBrainz's word: it leaves as no group, and no cover is read off it
    # (AI-CANON-ALBUM Q1, 2026-12-14; nothing stored derives from it). The
    # album's kind travels with it (`loose`, an input of its id: SINGLES-1 D3).
    albums = q(conn, """
        SELECT id::text AS id, title, title_latin, release_year, label,
               catalog_number, total_tracks, loose,
               CASE WHEN NOT x.ai THEN musicbrainz_id::text END AS musicbrainz_id,
               CASE WHEN NOT x.ai THEN mb_match_confidence::text END AS mb_match_confidence,
               COALESCE(cover_url, CASE WHEN NOT x.ai THEN %(caa_pre)s || musicbrainz_id::text || %(caa_suf)s
                                   END) AS cover_url
        FROM albums CROSS JOIN LATERAL (SELECT mb_match_confidence IS NOT DISTINCT FROM 'ai' AS ai) x
        WHERE id = ANY(%(ids)s::uuid[]) ORDER BY id""",
        {"ids": album_ids, "caa_pre": caa_pre, "caa_suf": caa_suf})
    album_tracks = q(conn, """
        SELECT album_id::text AS album_id, track_id::text AS track_id,
               disc, position, recording_mbid::text AS recording_mbid, length_ms
        FROM album_tracks WHERE album_id = ANY(%s::uuid[])
        ORDER BY album_id, disc, position""", [album_ids])
    # An artist's MBID the AI canon's artist tier gave is this node's
    # judgment, as its album groups are: it never travels (B-256, the
    # owner's word of 2026-12-02; B-433) — nor in an album's credit, nor as
    # what MusicBrainz says of the artist it names (a wrong pick would send
    # a wrong gender): MusicBrainz's word and type of an artist are read
    # over all its bindings at once, so one 'ai' among them sends neither
    # of this node's own (a word a bundle carried here still goes).
    yield "artists", q(conn, """
        SELECT id::text AS id, name, raw_name, name_latin,
               CASE WHEN x.ai AND artist_type IS DISTINCT FROM 'collaboration' THEN 'unknown'
                    ELSE artist_type::text END AS artist_type,
               -- MusicBrainz's word alone (CC0): a Person's gender, a group's
               -- voice, this node's or the one a bundle carried here; the
               -- Last.fm bio's reading never travels, nor a collaboration's,
               -- which is the bio's alone (VOICE-BUILD D5). `mb_gender` says
               -- whose word it is to an importer: a bundle made before
               -- 2026-12-10 carries the exporter's bio reading in `gender`;
               -- `gender` stays for the importers of before.
               w.word::text AS gender, w.word::text AS mb_gender,
               is_vocalist::text AS is_vocalist
        FROM artists
        CROSS JOIN LATERAL (SELECT EXISTS (SELECT 1 FROM artist_mbids am
                                            WHERE am.artist_id = artists.id AND am.confidence = 'ai') AS ai) x
        CROSS JOIN LATERAL (SELECT CASE WHEN artist_type = 'collaboration' THEN 'unknown'
                                        ELSE coalesce(CASE WHEN NOT x.ai THEN mb_artist_word(id) END,
                                                      carried_gender, 'unknown')
                                   END AS word) w
        WHERE id = ANY(%s::uuid[]) ORDER BY id""", [artist_ids])
    yield "albums", albums
    yield "tracks", q(conn, """
        SELECT id::text AS id, title, title_latin, occurrence
        FROM tracks WHERE id = ANY(%s::uuid[]) ORDER BY id""", [track_ids])
    yield "album_tracks", album_tracks
    yield "track_artists", q(conn, """
        SELECT track_id::text AS track_id, artist_id::text AS artist_id,
               role::text AS role
        FROM track_artists WHERE track_id = ANY(%s::uuid[]) AND source IS DISTINCT FROM 'tag'
        ORDER BY track_id, artist_id, role""", [track_ids])
    yield "album_artists", q(conn, """
        SELECT aa.album_id::text AS album_id, aa.artist_id::text AS artist_id,
               aa.role::text AS role,
               CASE WHEN NOT EXISTS (SELECT 1 FROM artist_mbids am
                                      WHERE am.mbid = aa.mbid AND am.artist_id = aa.artist_id
                                        AND am.confidence = 'ai')
                    THEN aa.mbid::text END AS mbid
        FROM album_artists aa WHERE aa.album_id = ANY(%s::uuid[])
        ORDER BY aa.album_id, aa.artist_id, aa.role""", [album_ids])
    yield "artist_mbids", q(conn, """
        SELECT mbid::text AS mbid, artist_id::text AS artist_id,
               confidence::text AS confidence, name, about
        FROM artist_mbids WHERE artist_id = ANY(%s::uuid[]) AND confidence <> 'ai'
        ORDER BY mbid""", [artist_ids])
    yield "genres", q(conn, """
        SELECT DISTINCT g.id::text AS id, g.name
        FROM genres g JOIN album_genres ag ON ag.genre_id = g.id
        WHERE ag.album_id = ANY(%s::uuid[]) ORDER BY id""", [album_ids])
    yield "album_genres", q(conn, """
        SELECT album_id::text AS album_id, genre_id::text AS genre_id,
               source, count
        FROM album_genres WHERE album_id = ANY(%s::uuid[])
        ORDER BY album_id, genre_id, source""", [album_ids])
    yield "album_descriptions", q(conn, """
        SELECT album_id::text AS album_id, source, summary, content, url
        FROM album_descriptions WHERE album_id = ANY(%s::uuid[])
        ORDER BY album_id, source""", [album_ids])
    if picks is not None:
        yield "seed_picks", [
            {"album_id": p["album_id"], "tier": p["tier"], "rank": p["rank"]}
            for p in sorted(picks, key=lambda p: p["rank"])
        ]


_ENVELOPE_SORT_KEYS = {
    "segments": lambda i: i["track_uuid"],
    "audio_features": lambda i: i["track_uuid"],
    "instruments": lambda i: i["track_uuid"],
    "track_mbids": lambda i: (i["track_uuid"], i["recording_mbid"]),
}

ANALYSIS_CATEGORIES = (("segments", sq.pull_segments),
                       ("audio_features", sq.pull_audio_features),
                       ("instruments", sq.pull_instruments),
                       ("track_mbids", sq.pull_track_mbids))


def _envelope(pull_result: dict) -> dict:
    pull_result["items"].sort(key=_ENVELOPE_SORT_KEYS[pull_result["category"]])
    return pull_result


def envelope_chunks(conn, track_ids: list[str], *,
                    chunk: int = sq.PULL_MAX_UUIDS):
    """Yield (category, envelope) — the VERBATIM output of the pull
    handlers in desktop/p2p/sync_queries.py, per chunk of `chunk` tracks,
    so the importer replays it through the ordinary verify-and-import gate.
    Every sealed analysis record the node serves, under its author's seal —
    what the node serves on the network is what it ships in a file (a grid
    of a model other than record_sig.SEGMENT_MODEL_UUID it holds and serves
    neither, since 2026-12-21)."""
    for i in range(0, len(track_ids), chunk):
        part = track_ids[i:i + chunk]
        for category, pull in ANALYSIS_CATEGORIES:
            yield category, _envelope(pull(conn, part))


def build_bundle(conn, picks: list[dict]) -> dict:
    album_ids = sorted(p["album_id"] for p in picks)
    track_ids, artist_ids = collect_ids(conn, album_ids)
    analysis: dict = {}
    for category, env in envelope_chunks(conn, track_ids):
        merged = analysis.setdefault(
            category, {"category": category, "items": [], "batches": {}})
        merged["items"].extend(env["items"])
        merged["batches"].update(env["batches"])
    for env in analysis.values():
        _envelope(env)
    structural = dict(structural_sections(conn, album_ids, track_ids, artist_ids, picks=picks))
    said = {p["album_id"]: p["description"] for p in picks if p.get("description")}
    structural["album_descriptions"] = sorted(
        [d for d in structural["album_descriptions"]
         if not (d["source"] == CURATED and d["album_id"] in said)]
        + [{"album_id": album, "source": CURATED, "summary": d["summary"], "content": d["content"], "url": None}
           for album, d in said.items()],
        key=lambda d: (d["album_id"], d["source"]))
    return {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "identity_rule": IDENTITY_RULE,
        # what its records were sealed under, read by the importer before
        # any of them (seed_import._readable_envelopes)
        "record_versions": dict(RECORD_VERSIONS),
        "matcher_version": rs.MATCHER_VERSION,
        "manifest": [
            {"rank": p["rank"], "tier": p["tier"], "artist": p["artist"],
             "title": p["title"], "album_id": p["album_id"],
             "owned_on_master": p["owned_on_master"]}
            for p in sorted(picks, key=lambda p: p["rank"])
        ],
        "structural": structural,
        "analysis": analysis,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", action="store_true",
                        help="print the coverage table and exit without exporting")
    parser.add_argument("--derive", action="store_true",
                        help="write the picks' tracklists as they stand now, and exit")
    args = parser.parse_args()

    conn = psycopg2.connect(settings.database_url)
    try:
        picks = _resolve_picks(conn, seed_manifest.load())
        if args.derive:
            return derive(conn, picks)
        fatal, warns, report = _coverage(conn, picks)

        shipped = [p for p in picks if not p["_problems"]]
        excluded = [p for p in picks if p["_problems"]]
        if args.report:
            for r in report:
                suffix = f" ({r['tracks']} tracks)" if r.get("tracks") else ""
                print(f"{r['status']:>14}  {r['label']}{suffix}")
            print()
        for w in warns:
            print(f"WARN  {w}")
        if fatal:
            print(f"\n{len(excluded)} pick(s) excluded for {len(fatal)} integrity gap(s):")
            for f in fatal:
                print(f"EXCLUDED  {f}")
        if args.report:
            print(f"\n{len(shipped)}/{len(picks)} picks would ship"
                  + ("" if excluded else " — coverage green"))
            return 1 if excluded else 0
        if not shipped:
            print("nothing to export — every pick is excluded")
            return 1

        bundle = build_bundle(conn, shipped)
    finally:
        conn.close()

    raw = json.dumps(bundle, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False).encode("utf-8")
    BUNDLE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(BUNDLE_PATH, "wb") as fh:
        with gzip.GzipFile(fileobj=fh, mode="wb", mtime=0) as gz:
            gz.write(raw)
    seg_tracks = len(bundle["analysis"]["segments"]["items"])
    info = {
        "version": BUNDLE_VERSION,
        "url": RELEASE_URL,
        "sha256": hashlib.sha256(BUNDLE_PATH.read_bytes()).hexdigest(),
        "size": BUNDLE_PATH.stat().st_size,
        "picks": len(shipped),
        "analyzed_tracks": seg_tracks,
    }
    BUNDLE_INFO_PATH.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(f"exported {len(shipped)}/{len(picks)} picks, {seg_tracks} analyzed tracks: "
          f"{BUNDLE_PATH} ({info['size'] / 1_048_576:.1f} MB gz, "
          f"{len(raw) / 1_048_576:.1f} MB raw)\n"
          f"digest written to {BUNDLE_INFO_PATH} — publish with "
          f"scripts/seed-publish.sh, then commit backend/seed/bundle.json")
    return 1 if excluded else 0


if __name__ == "__main__":
    sys.exit(main())
