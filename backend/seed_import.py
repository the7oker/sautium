"""Import the cold-start seed bundle.

The bundle is not in the tree: a 17 MB artifact regenerated whenever the
master re-signs, and every version once committed would sit in the history
of every clone for good. backend/seed/bundle.json (tracked, written by
seed_export.py) names the current version, its download URL — a GitHub
Release asset — and its sha256; the file itself lives under
settings.seed_dir and is fetched on the first start that needs it. A file
whose digest does not match is discarded, and the import waits for the
next start like any other transient failure here.

Runs once per node from db_migrate.apply_pending, keyed by the `seed_v{N}`
marker row (N from bundle.json), once the node is past the analysis
records' cutover (`analysis_records_v4`) — the marker is written only after
a COMPLETE import, so a partial landing (killed boot, transient DB error, no
network yet) retries on the next start. A bundle states the record version
of each analysis category it was built under (`record_versions`; the
exporter writes them since 2026-12-05, the first bundle to carry them is
seed v5; seed v4, which states none, is read as of its own —
_UNSTATED_RECORDS): a category of a version this release's gate does not
verify is skipped whole and said once, and the import is complete without
it — the next bundle, built under a release that reads it, brings it (seed
v4's bindings are track_mbid v2; this release verifies v3). A category of the
version it states whose records fail the gate leaves the node holding less
than the bundle names — no marker, and the next start tries again.
Every statement is idempotent: structural rows land with ON CONFLICT DO
NOTHING (a node that already holds a row keeps its own — the master and any
owning node are no-ops by construction), and the analysis half replays the
bundle's verbatim pull envelopes through SyncClient._import_items — the
same verify-and-import gate a P2P pull uses, so seals are checked and
first-hand rows are protected identically.

A failure here never gates the service: the node without the seed is a
fully functional pre-seed node, so errors are logged loudly and retried
next boot instead of failing startup.
"""

import gzip
import hashlib
import json
import logging
import os
import tempfile
import urllib.request
from pathlib import Path

import psycopg2
import psycopg2.extras
import sqlalchemy.exc

from canon.occurrence import settle_slots
from config import settings
from credits import CREDITS_LOCK_KEY
from desktop import tls_trust
from desktop.p2p import record_sig as rs
from uuid_utils import IDENTITY_RULE

logger = logging.getLogger(__name__)

BUNDLE_INFO_PATH = Path(__file__).resolve().parent / "seed" / "bundle.json"
DOWNLOAD_TIMEOUT_S = 60

# The record version of each analysis category the import gate verifies — the
# gate's copy of record_sig, desktop's. seed_export states it in the bundle.
RECORD_VERSIONS = {
    "segments": rs.SEGMENT_RECORD_VERSION,
    "audio_features": rs.FEATURES_RECORD_VERSION,
    "instruments": rs.INSTRUMENTS_RECORD_VERSION,
    "track_mbids": rs.TRACK_MBID_RECORD_VERSION,
}
_ANALYSIS_CATEGORIES = tuple(RECORD_VERSIONS)
# What seed v4 — the last bundle made before a bundle stated its records
# (2026-11-10) — was built under; a bundle that states none is read as it.
# Every bundle before v5 predates track_mbid v3 (CANON-CLASSICAL, 2026-11-19).
_UNSTATED_RECORDS = {"segments": 3, "audio_features": 4, "instruments": 1, "track_mbids": 2}

# (bundle section, INSERT statement, VALUES template, columns) in FK order,
# with imported=TRUE — honest provenance. No structural row carries a seal
# (CARRY-BY-ID-1): a bundle of before, seed v4 the published one, gives its
# albums and slots seal columns, which are not read.
_STRUCTURAL_INSERTS = [
    ("artists",
     "INSERT INTO artists (id, name, raw_name, name_latin, artist_type, gender, is_vocalist) VALUES %s ON CONFLICT DO NOTHING",
     "(%s::uuid, %s, %s, %s, %s::artist_type, %s::artist_gender, %s::artist_vocalist)",
     ("id", "name", "raw_name", "name_latin", "artist_type", "gender", "is_vocalist")),
    ("albums",
     """INSERT INTO albums (id, title, title_latin, release_year, label, catalog_number,
                            total_tracks, musicbrainz_id, mb_match_confidence, cover_url, imported)
        VALUES %s ON CONFLICT DO NOTHING""",
     "(%s::uuid, %s, %s, %s, %s, %s, %s, %s::uuid, %s::mb_match_confidence, %s, TRUE)",
     ("id", "title", "title_latin", "release_year", "label", "catalog_number",
      "total_tracks", "musicbrainz_id", "mb_match_confidence", "cover_url")),
    # a bundle made before tracks.occurrence carries none: every track a first
    ("tracks",
     "INSERT INTO tracks (id, title, title_latin, occurrence) VALUES %s ON CONFLICT DO NOTHING",
     "(%s::uuid, %s, %s, coalesce(%s::smallint, 1))",
     ("id", "title", "title_latin", "occurrence")),
    ("album_tracks",
     """INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid,
                                  length_ms, imported)
        VALUES %s ON CONFLICT DO NOTHING""",
     "(%s::uuid, %s::uuid, %s, %s, %s::uuid, %s, TRUE)",
     ("album_id", "track_id", "disc", "position", "recording_mbid", "length_ms")),
    ("track_artists",
     "INSERT INTO track_artists (track_id, artist_id, role) VALUES %s ON CONFLICT DO NOTHING",
     "(%s::uuid, %s::uuid, %s::credit_role)",
     ("track_id", "artist_id", "role")),
    ("album_artists",
     "INSERT INTO album_artists (album_id, artist_id, role, mbid) VALUES %s ON CONFLICT DO NOTHING",
     "(%s::uuid, %s::uuid, %s::credit_role, %s::uuid)",
     ("album_id", "artist_id", "role", "mbid")),
    ("artist_mbids",
     "INSERT INTO artist_mbids (mbid, artist_id, confidence, name, about) VALUES %s ON CONFLICT DO NOTHING",
     "(%s::uuid, %s::uuid, %s::mb_match_confidence, %s, %s)",
     ("mbid", "artist_id", "confidence", "name", "about")),
    ("genres",
     "INSERT INTO genres (id, name) VALUES %s ON CONFLICT DO NOTHING",
     "(%s::uuid, %s)",
     ("id", "name")),
    ("album_genres",
     "INSERT INTO album_genres (album_id, genre_id, source, count) VALUES %s ON CONFLICT DO NOTHING",
     "(%s::uuid, %s::uuid, %s, %s)",
     ("album_id", "genre_id", "source", "count")),
    ("album_descriptions",
     "INSERT INTO album_descriptions (album_id, source, summary, content, url) VALUES %s ON CONFLICT DO NOTHING",
     "(%s::uuid, %s, %s, %s, %s)",
     ("album_id", "source", "summary", "content", "url")),
    ("seed_picks",
     "INSERT INTO seed_picks (album_id, tier, rank) VALUES %s ON CONFLICT DO NOTHING",
     "(%s::uuid, %s, %s)",
     ("album_id", "tier", "rank")),
]

def bundle_info() -> dict | None:
    """The tracked description of the current bundle — version, url, sha256,
    size; None in a tree that ships no seed."""
    if not BUNDLE_INFO_PATH.exists():
        return None
    return json.loads(BUNDLE_INFO_PATH.read_text(encoding="utf-8"))


def bundle_path(info: dict) -> Path:
    return Path(settings.seed_dir) / f"seed_v{info['version']}.json.gz"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_bundle(info: dict) -> Path | None:
    """The bundle file `info` describes, downloaded when absent; None when it
    cannot be had right now (no network, a cut transfer, a digest mismatch)
    — the caller skips and the next start tries again."""
    path = bundle_path(info)
    if path.exists():
        if _sha256(path) == info["sha256"]:
            return path
        logger.warning("seed: %s does not match bundle.json — fetching again", path.name)
        path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", delete=False)
    tmp.close()
    try:
        logger.info("seed: downloading %s (%.1f MB)", info["url"], info["size"] / 1_048_576)
        with urllib.request.urlopen(info["url"], timeout=DOWNLOAD_TIMEOUT_S,
                                    context=tls_trust.context()) as resp, \
                open(tmp.name, "wb") as out:
            while chunk := resp.read(1 << 20):
                out.write(chunk)
        if _sha256(Path(tmp.name)) != info["sha256"]:
            logger.error("seed: the downloaded bundle does not match the digest in "
                         "bundle.json — discarded")
            return None
        os.replace(tmp.name, path)
        return path
    except OSError as e:          # urllib's URLError is one, as is a full disk
        logger.warning("seed: download failed, will retry next start: %s", e)
        return None
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


def _load_bundle(info: dict) -> dict | None:
    path = ensure_bundle(info)
    if path is None:
        return None
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def phantom_layer_off(conn) -> bool:
    """True only when the owner EXPLICITLY switched the phantom layer off —
    a missing row is the default (on), per settings._DEFAULTS."""
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM user_settings WHERE key = 'discovery.phantom_layer'")
        row = cur.fetchone()
    return row is not None and row[0] is False


# The node's own phantom mint (not imported, no copy) of a release group an
# imported phantom row holds alone — no row of the group has a copy (editions
# are the folder rule's), and no second imported row stands beside it (two
# authors' rows: which one is the group's is not this node's to say). `:ids` narrows to the
# imported rows given, NULL is every one.
_MINT_PAIRS_SQL = """
    SELECT m.id::text AS mint, i.id::text AS imported
      FROM albums i
      JOIN albums m ON m.musicbrainz_id = i.musicbrainz_id AND NOT m.imported
     WHERE i.imported
       AND (CAST(:ids AS uuid[]) IS NULL OR i.id = ANY(CAST(:ids AS uuid[])))
       AND NOT EXISTS (SELECT 1 FROM albums g JOIN album_variants av ON av.album_id = g.id
                        WHERE g.musicbrainz_id = i.musicbrainz_id)
       AND NOT EXISTS (SELECT 1 FROM albums o
                        WHERE o.musicbrainz_id = i.musicbrainz_id AND o.imported AND o.id <> i.id)
     ORDER BY i.id, m.id
"""


def fold_phantom_mints(db, album_ids=None) -> dict:
    """B-262: an imported phantom album takes the place of this node's own
    mint of the same release group — the mint folded into it by the canon's
    album merge (`_update_album_uuid`: what the imported row lacks moves, the
    mint's row goes), then the mint's tracks nothing refers to any more
    (ORPHAN_TRACK_SQL: a heard, analysed or queued one stays). The imported
    row keeps: it is its author's, and the records that came with it name
    its tracks; the mint is this node's own derivation, made again. The
    result is the state of a node whose seed landed before its first mint:
    where the imported row holds a tracklist the mint's slots are dropped,
    not moved — the mint may have picked another release of the group, and
    its slots would fill the positions the author's release lacks (B-267
    (a)). On `db`'s transaction; the caller commits."""
    from sqlalchemy import text
    from canon.identity import ORPHAN_TRACK_SQL, _update_album_uuid
    st = {"pairs": 0, "slots_dropped": 0, "tracks_removed": 0}
    ids = None if album_ids is None else sorted({str(a) for a in album_ids})
    if ids == []:
        return st
    pairs = db.execute(text(_MINT_PAIRS_SQL), {"ids": ids}).mappings().all()
    if not pairs:
        return st
    tracks = [r[0] for r in db.execute(text(
        "SELECT DISTINCT track_id::text FROM album_tracks WHERE album_id = ANY(CAST(:m AS uuid[]))"),
        {"m": [p["mint"] for p in pairs]})]
    for p in pairs:
        st["slots_dropped"] += db.execute(text("""
            DELETE FROM album_tracks m WHERE m.album_id = :mint
               AND EXISTS (SELECT 1 FROM album_tracks i WHERE i.album_id = :imported)"""),
            p).rowcount
        _update_album_uuid(db, p["mint"], p["imported"])
    st["pairs"] = len(pairs)
    st["tracks_removed"] = db.execute(text(
        f"DELETE FROM tracks t WHERE t.id = ANY(CAST(:t AS uuid[])) AND {ORPHAN_TRACK_SQL.format(t='t')}"),
        {"t": tracks}).rowcount
    logger.info("phantom mints folded into the imported rows of their groups: %s", st)
    return st


# The slots a fold before B-267 (a) moved into an imported phantom row, by the
# fold's own rule: this node's own MusicBrainz slots (not imported)
# beside its author's imported ones, on an album with no copy, where the
# author's tracklist stands whole — every disc
# from the first, every position of each from the first (or a pregap's 0),
# imported: the fold
# moved the mint's slots only into the places the author's release lacks. A
# node's own tracklist minted on an imported row before its author's slots
# arrived kept its places (theirs land ON CONFLICT DO NOTHING), so the
# author's has holes there, and it stays. A hand-run remint over the
# author's whole tracklist is dropped alike: the author's tracklist wins.
_FOLDED_MINT_SLOTS_SQL = """
    DELETE FROM album_tracks m USING albums al
     WHERE al.id = m.album_id AND al.imported AND NOT m.imported
       AND NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
       AND (SELECT count(DISTINCT i.disc) = max(i.disc) FROM album_tracks i
             WHERE i.album_id = al.id AND i.imported)
       AND NOT EXISTS (SELECT 1 FROM album_tracks i WHERE i.album_id = al.id AND i.imported
                        GROUP BY i.disc
                       HAVING min(i.position) > 1 OR max(i.position) < 1
                           OR count(*) <> max(i.position) - min(i.position) + 1)
    RETURNING m.track_id::text
"""


def drop_folded_mint_slots(db) -> dict:
    """The pairs a fold of before B-267 (a) made (0.3.4's
    phantom_group_fold_v1): the mint's slots it moved into the imported row
    dropped by the fold's own rule — the author's tracklist alone — then
    their tracks nothing refers to any more (a heard, analysed or queued one
    stays). On `db`'s transaction; the caller commits."""
    from sqlalchemy import text
    from canon.identity import ORPHAN_TRACK_SQL
    dropped = [r[0] for r in db.execute(text(_FOLDED_MINT_SLOTS_SQL))]
    st = {"slots_dropped": len(dropped), "tracks_removed": 0}
    if dropped:
        st["tracks_removed"] = db.execute(text(
            f"DELETE FROM tracks t WHERE t.id = ANY(CAST(:t AS uuid[])) AND {ORPHAN_TRACK_SQL.format(t='t')}"),
            {"t": sorted(set(dropped))}).rowcount
    logger.info("the mint's slots an earlier fold moved into imported rows, dropped: %s", st)
    return st


def insert_structural(conn, structural: dict, fold: bool = True,
                      whole_picks: bool = False) -> list:
    """Structural rows in FK order; every statement is
    ON CONFLICT DO NOTHING (a node that holds a row keeps its own — a slot
    whose place holds another track of its recording is judged after,
    _take_places). Shared
    with the share import (backend/share.py), which feeds it one section
    chunk at a time — from a CLI's process, so the rows are said to the
    pages with their commit (NOTIFY sautium_library: the streaming
    library's footprint is theirs), as the records are
    (SyncClient._import_items).

    The tracklists it lands take the mint's rule (canon.occurrence): a
    bundle made before it carries the slots of one release titled alike on
    one track, and those are split as the node's own were.

    Before the slots are settled, this node's own mint of a group whose
    imported row's tracklist lands here is folded into that row
    (fold_phantom_mints) — once the whole tracklist is in, so the author's
    slots hold their positions. A caller that gives the rows in pieces (the
    share import: a section at a time, a section in lines of 500 rows, one
    album's slots across two) passes `fold=False` and folds once after the
    last (land_tracklists), handing it what each call returned: the
    incoming slots whose place this node holds for another track, which
    that fold judges (_take_places).

    `whole_picks` (the seed's import, which gives every row at once): a
    pick's tracklist is the bundle's, written whole (_clear_pick_places)."""
    from canon.identity import ORPHAN_TRACK_SQL
    slotted = {s["album_id"] for s in structural.get("album_tracks") or []}
    with conn.cursor() as cur:
        # The derives' lock before the first row, the order every writer of
        # slots keeps (credits.lock_credits): the canon's settles move slots
        # under it, and one would wait on a slot written here uncommitted
        # while this transaction waited for the lock to take a place
        # (_take_places) — a deadlock
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (CREDITS_LOCK_KEY,))
        cleared = _clear_pick_places(cur, structural) if whole_picks else []
        for section, sql, template, columns in _STRUCTURAL_INSERTS:
            rows = [tuple(item.get(col) for col in columns)
                    for item in structural.get(section) or []]
            if rows:
                psycopg2.extras.execute_values(cur, sql, rows, template=template,
                                               page_size=500)
        if cleared:
            cur.execute(f"DELETE FROM tracks t WHERE t.id = ANY(%s::uuid[]) "
                        f"AND {ORPHAN_TRACK_SQL.format(t='t')}", [cleared])
        cur.execute("NOTIFY sautium_library")
        held = _held_places(cur, structural.get("album_tracks") or [])
    if fold:
        land_tracklists(conn, slotted, held)
        return []
    settle_slots(conn, slotted)
    conn.commit()
    return held


def _clear_pick_places(cur, structural: dict) -> list:
    """A seed pick's tracklist is MusicBrainz's, written whole
    (CARRY-BY-ID-1), and the bundle's is: of each pick whose tracklist it
    carries, the rows here that are not one of its places as it states
    them — (disc, position, recording, length) — go before it lands,
    whatever wrote them (an earlier seed's, this node's own mint of another
    release, a copy's tags of before 2026-12-08). A row that agrees stays
    on the track it holds: a copy's own (slots_onto_copies put it there),
    or this node's mint, whose place the incoming row takes (_take_places).
    Returns the tracks of the rows that went, for the orphans among them to
    go after the insert."""
    picks = {p["album_id"] for p in structural.get("seed_picks") or []}
    rows = [r for r in structural.get("album_tracks") or [] if r["album_id"] in picks]
    if not rows:
        return []
    cur.execute("""
        DELETE FROM album_tracks e
         WHERE e.album_id = ANY(%(albums)s::uuid[])
           AND NOT EXISTS (
               SELECT 1 FROM unnest(%(al)s::uuid[], %(d)s::int[], %(p)s::int[], %(r)s::uuid[],
                                    %(l)s::int[]) AS i(album_id, disc, position, rec, len)
                WHERE i.album_id = e.album_id AND i.disc = e.disc AND i.position = e.position
                  AND i.rec IS NOT DISTINCT FROM e.recording_mbid
                  AND i.len IS NOT DISTINCT FROM e.length_ms)
        RETURNING e.track_id::text""",
                {"albums": sorted({r["album_id"] for r in rows}),
                 "al": [r["album_id"] for r in rows], "d": [r.get("disc") or 1 for r in rows],
                 "p": [r["position"] for r in rows], "r": [r.get("recording_mbid") for r in rows],
                 "l": [r.get("length_ms") for r in rows]})
    gone = sorted({t for (t,) in cur.fetchall()})
    if gone:
        logger.info("seed picks' rows that are not their tracklist's places, gone before it lands: %d",
                    cur.rowcount)
    return gone


def _held_places(cur, rows: list) -> list:
    """Of the incoming slots `rows`, the ones whose place this node's row
    holds for another track (their insert did nothing), each with that
    track as `held`."""
    if not rows:
        return []
    cur.execute("""
        SELECT i.n, e.track_id::text AS held
          FROM unnest(%(al)s::uuid[], %(d)s::int[], %(p)s::int[], %(t)s::uuid[])
               WITH ORDINALITY AS i(album_id, disc, position, track_id, n)
          JOIN album_tracks e ON e.album_id = i.album_id AND e.disc = i.disc
                             AND e.position = i.position AND e.track_id <> i.track_id
         ORDER BY i.n""",
                {"al": [r["album_id"] for r in rows], "d": [r["disc"] for r in rows],
                 "p": [r["position"] for r in rows], "t": [r["track_id"] for r in rows]})
    return [{**rows[n - 1], "held": held} for n, held in cur.fetchall()]


def land_tracklists(conn, album_ids, held=()) -> None:
    """The imported tracklists of `album_ids` landed, under the derives'
    lock taken first: the places `held`
    (insert_structural's) judged (_take_places), this node's own mint of
    each one's group folded in (fold_phantom_mints, through a Session over
    `conn`), the slots settled, and `conn` committed — what the caller's
    cursors wrote in the same transaction."""
    from credits import lock_credits
    from database import session_on
    db = session_on(conn)
    try:
        lock_credits(db)
        took = _take_places(conn, db, held)
        if fold_phantom_mints(db, album_ids)["pairs"] or took:
            with conn.cursor() as cur:
                cur.execute("NOTIFY sautium_library")
        settle_slots(conn, album_ids)
        conn.commit()
    finally:
        db.close()


# Of the places an incoming slot found held by another track (`held`), the
# ones its author's row takes: the track there is of the same recording,
# on an album with no copy here — an imported row (a seed of before, a
# peer's) or this node's own mint alike: B-262's rule, the
# author's tracklist over the node's own derivation, at the same album id.
# Where a copy is here, its own slots_onto_copies governs. A slot with no
# recording is not the same one.
_TAKES_PLACE_SQL = """
    SELECT i.n,
           e.recording_mbid IS NOT NULL AND i.rec IS NOT NULL
             AND (e.recording_mbid = i.rec OR NOT {same_not}) AS same,
           NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = e.album_id) AS yields
      FROM unnest(%(al)s::uuid[], %(d)s::int[], %(p)s::int[], %(h)s::uuid[], %(r)s::uuid[])
           WITH ORDINALITY AS i(album_id, disc, position, held, rec, n)
      JOIN album_tracks e ON e.album_id = i.album_id AND e.disc = i.disc
                         AND e.position = i.position AND e.track_id = i.held
     ORDER BY i.n"""


def _take_places(conn, db, held: list) -> int:
    """The incoming slots of `held` whose author's row takes its place
    (_TAKES_PLACE_SQL) land there whole, and the
    track this node held there goes into the incoming one where nothing
    else holds it (`_update_track_uuid`: its listens, analysis — an
    imported record's seal shed, so the incoming sealed one replaces it —
    bindings and spent demo play go along; the incoming track's own primary
    credit stays the one). The seed of before a slot changed its track
    (COPY-SLOTS-1) thus converges on the new one; an import of the same
    bundle again finds no place held. A place another recording holds keeps
    its row (counted, said). On `conn`'s transaction, under the derives'
    lock its caller took first (a merge carries credits). Returns how many
    places were taken."""
    if not held:
        return 0
    from canon.identity import ORPHAN_TRACK_SQL, _update_track_uuid
    from canon.occurrence import _SAME_RECORDING_NOT
    section = next(x for x in _STRUCTURAL_INSERTS if x[0] == "album_tracks")
    _, insert_sql, template, columns = section
    with conn.cursor() as cur:
        cur.execute(_TAKES_PLACE_SQL.format(
            same_not=_SAME_RECORDING_NOT.format(a="e.recording_mbid", b="i.rec")),
                    {"al": [h["album_id"] for h in held], "d": [h["disc"] for h in held],
                     "p": [h["position"] for h in held], "h": [h["held"] for h in held],
                     "r": [h.get("recording_mbid") for h in held]})
        judged = cur.fetchall()
        taking, other = [], 0
        for n, same, yields in judged:
            h = held[n - 1]
            if not same:
                other += 1
                logger.debug("seed slot %s %s/%s: the place holds another recording's track %s",
                             h["album_id"], h["disc"], h["position"], h["held"])
            elif yields:
                taking.append(h)
        if other:
            logger.info("seed slots at a place this node holds for another recording, kept: %d", other)
        if not taking:
            return 0
        for h in taking:
            cur.execute("DELETE FROM album_tracks WHERE album_id = %s::uuid AND disc = %s "
                        "AND position = %s AND track_id = %s::uuid",
                        [h["album_id"], h["disc"], h["position"], h["held"]])
        psycopg2.extras.execute_values(
            cur, insert_sql, [tuple(h.get(c) for c in columns) for h in taking],
            template=template, page_size=500)
        into: dict = {}
        for h in taking:
            into.setdefault(h["held"], set()).add(h["track_id"])
        merged = 0
        for old in sorted(into):
            cur.execute("""SELECT (SELECT count(*) FROM album_tracks WHERE track_id = %(t)s::uuid)
                                + (SELECT count(*) FROM media_files WHERE track_id = %(t)s::uuid)
                                + (SELECT count(*) FROM hqp_library_files WHERE track_id = %(t)s::uuid)""",
                        {"t": old})
            if len(into[old]) != 1 or cur.fetchone()[0]:
                continue
            new = next(iter(into[old]))
            cur.execute("SELECT array_agg(artist_id::text) FROM track_artists "
                        "WHERE track_id = %s::uuid AND role = 'primary'", [new])
            heads = cur.fetchone()[0]
            _update_track_uuid(db, old, new)
            if heads:
                cur.execute("DELETE FROM track_artists WHERE track_id = %s::uuid AND role = 'primary' "
                            "AND NOT artist_id = ANY(%s::uuid[])", [new, heads])
            merged += 1
        cur.execute(f"DELETE FROM tracks t WHERE t.id = ANY(%s::uuid[]) AND {ORPHAN_TRACK_SQL.format(t='t')}",
                    [sorted(into)])
        logger.info("seed slots that took the place of this node's track of their recording: %d "
                    "(%d tracks merged in, %d removed)", len(taking), merged, cur.rowcount)
    return len(taking)


def _count_present(conn, sql: str, ids: list[str]) -> int:
    if not ids:
        return 0
    with conn.cursor() as cur:
        cur.execute(sql, [ids])
        return int(cur.fetchone()[0])


# Presence-based completeness: "does the node now hold the layer", counted
# by entity — indifferent to whether the import inserted the row or the
# precedence rules kept a local/first-hand one (both are success). A binding's
# entity is its recording, the table's key: a node whose own binding holds the
# recording on another track keeps it, and holds the layer.
_PRESENCE_SQL = {
    "segments": ("SELECT COUNT(DISTINCT track_id) FROM embeddings WHERE track_id = ANY(%s::uuid[])",
                 "track_uuid"),
    "audio_features": ("SELECT COUNT(DISTINCT track_id) FROM audio_features WHERE track_id = ANY(%s::uuid[])",
                       "track_uuid"),
    "instruments": ("SELECT COUNT(DISTINCT track_id) FROM track_instruments WHERE track_id = ANY(%s::uuid[])",
                    "track_uuid"),
    "track_mbids": ("SELECT COUNT(*) FROM track_mbids WHERE recording_mbid = ANY(%s::uuid[])",
                    "recording_mbid"),
}


def _check_completeness(conn, bundle: dict, envelopes: dict) -> dict:
    """Per-category {expected, present}; expected = distinct entities in the
    bundle envelope (or rows for the structural anchors)."""
    out = {}
    pick_ids = [p["album_id"] for p in bundle["structural"]["seed_picks"]]
    out["seed_picks"] = {
        "expected": len(pick_ids),
        "present": _count_present(
            conn, "SELECT COUNT(*) FROM seed_picks WHERE album_id = ANY(%s::uuid[])",
            pick_ids),
    }
    out["albums"] = {
        "expected": len(bundle["structural"]["albums"]),
        "present": _count_present(
            conn, "SELECT COUNT(*) FROM albums WHERE id = ANY(%s::uuid[])",
            [a["id"] for a in bundle["structural"]["albums"]]),
    }
    for category, envelope in envelopes.items():
        sql, key = _PRESENCE_SQL[category]
        entities = sorted({item[key] for item in envelope["items"]})
        out[category] = {
            "expected": len(entities),
            "present": _count_present(conn, sql, entities),
        }
    return out


def _readable_envelopes(bundle: dict) -> dict:
    """The bundle's analysis envelopes this release's gate verifies, by
    category. One whose stated record version is not this release's is
    skipped whole and said once — its records would each fail a gate that
    rebuilds their seals in another grammar. A bundle stating a matcher above
    this release's has its bindings of such a matcher skipped, said once: the
    importer refuses each (_import_track_mbids), and the import would never
    complete."""
    stated = bundle.get("record_versions")
    said = ", ".join(f"{c} v{v}" for c, v in (stated or _UNSTATED_RECORDS).items())
    if stated is None:
        logger.info("seed: bundle v%s states no record versions — read as seed v4's: %s",
                    bundle.get("version"), said)
        stated = _UNSTATED_RECORDS
    else:
        logger.info("seed: bundle v%s carries %s, bindings by matchers up to v%s",
                    bundle.get("version"), said, bundle.get("matcher_version"))
    envelopes = {}
    for category in _ANALYSIS_CATEGORIES:
        if category not in bundle["analysis"]:
            continue
        if stated.get(category) != RECORD_VERSIONS[category]:
            logger.info("seed: the bundle's %s are records of v%s and this release verifies v%d — "
                        "skipped; a bundle built under this release brings them",
                        category, stated.get(category), RECORD_VERSIONS[category])
            continue
        envelopes[category] = bundle["analysis"][category]
    bindings = envelopes.get("track_mbids")
    if bindings is not None and bundle.get("matcher_version", 0) > rs.MATCHER_VERSION:
        made = [i for i in bindings["items"] if i["matcher_version"] <= rs.MATCHER_VERSION]
        logger.info("seed: %d of the bundle's %d bindings are by a matcher above this release's v%d — "
                    "skipped", len(bindings["items"]) - len(made), len(bindings["items"]),
                    rs.MATCHER_VERSION)
        envelopes["track_mbids"] = {**bindings, "items": made}
    return envelopes


def apply_seed(conn, db_dsn: str, info: dict) -> dict:
    """Import the bundle `info` describes. Returns {"complete": bool, ...};
    the caller writes the marker only on complete=True."""
    # Before the bundle is fetched: a node whose streaming library is off
    # (a small board from its birth) downloads none of it
    if phantom_layer_off(conn):
        logger.info("seed: discovery.phantom_layer is explicitly off — skipping")
        return {"complete": False, "skipped": "phantom_layer_off"}

    bundle = _load_bundle(info)
    if bundle is None:
        return {"complete": False, "skipped": "bundle_unavailable"}

    if bundle.get("identity_rule") != IDENTITY_RULE:
        logger.error(
            "seed: bundle identity rule v%s does not match this node's v%s — "
            "skipping; the fix is re-exporting the bundle on the current rule",
            bundle.get("identity_rule"), IDENTITY_RULE)
        return {"complete": False, "skipped": "identity_rule_mismatch"}

    out: dict = {"complete": False}
    try:
        insert_structural(conn, bundle["structural"], whole_picks=True)
    except (psycopg2.Error, sqlalchemy.exc.DBAPIError) as e:
        conn.rollback()
        logger.error("seed: structural import failed, will retry next start: %s", e)
        out["error"] = str(e)[:500]
        return out

    envelopes = _readable_envelopes(bundle)

    from desktop.sync_client import SyncClient
    client = SyncClient(api_client=None, db_dsn=db_dsn)
    try:
        for category, envelope in envelopes.items():
            if envelope["items"]:
                # _import_items verifies every seal, honors first-hand
                # precedence and commits per category — a mid-run failure
                # leaves prior categories landed and this one retried next
                # boot.
                client._import_items(category, envelope)
    finally:
        client._close_conn()

    counts = _check_completeness(conn, bundle, envelopes)
    out["counts"] = {k: v["present"] for k, v in counts.items()}
    short = {k: v for k, v in counts.items() if v["present"] < v["expected"]}
    if short:
        logger.warning(
            "seed: incomplete, will retry next start — %s",
            ", ".join(f"{k} {v['present']}/{v['expected']}" for k, v in short.items()))
        return out

    out["complete"] = True
    logger.info("seed: imported %d picks (%d albums, %d analyzed tracks)",
                counts["seed_picks"]["present"], counts["albums"]["present"],
                counts.get("segments", {}).get("present", 0))
    return out
