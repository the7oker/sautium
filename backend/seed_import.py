"""Import the cold-start seed bundle.

The bundle is not in the tree: a 17 MB artifact regenerated whenever the
master re-signs, and every version once committed would sit in the history
of every clone for good. backend/seed/bundle.json (tracked, written by
seed_export.py) names the current version, its download URL — a GitHub
Release asset — and its sha256; the file itself lives under
settings.seed_dir and is fetched on the first start that needs it. A file
whose digest does not match is discarded, and the import waits for the
next start like any other transient failure here — but for a network that
is not there, whose return this process hears and tries again at (since
2026-12-24, B-611: § An import that waits for the network, below).

Runs once per node from db_migrate.apply_pending, keyed by the `seed_v{N}`
marker row (N from bundle.json), once the node is past the analysis
records' cutover (`analysis_records_v4`) — the marker is written only after
a COMPLETE import, so a partial landing (a transient DB error) retries on
the next start; a killed one waits (below). A bundle
states the record version of each analysis category it was built under
(`record_versions`; the exporter writes them since 2026-12-05, the first
bundle to carry them is seed v5; seed v4, which states none, is read as of
its own —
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
fully functional pre-seed node, so errors are logged loudly, the attempt
closed incomplete, and retried next boot instead of failing startup.

The bundle is never held whole (SEED-MEM-1, 2026-12-08: seed v4's import
took a 1 GB board's backend past its memory and the kill ran again at every
start). It is walked twice as a stream (_walk): the first pass keeps its
head, its structural half and each category's batches; the second hands each
category to the gate in chunks of CHUNK_TRACKS items. Its memory is a chunk's
and the structural half's, whatever the number of analysed tracks.

Each import is an attempt on record (`seed_attempts`, one row per bundle
version): written open before the bundle is read, closed at its end. A start
that finds it open — a process killed in it, by memory or a power cut — does
not run it (it would die the same way at every start): it says it (a
warning, the support event `migration.waiting`, the owner's notice
`seed.interrupted`), and the import runs again on the owner's Load again or
once at the first start under another release.
"""

import asyncio
import codecs
import gzip
import hashlib
import json
import logging
import os
import tempfile
import threading
import urllib.error
import urllib.request
import zlib
from pathlib import Path

import psycopg2
import psycopg2.extras
import sqlalchemy.exc

from canon.occurrence import settle_slots
from config import settings
from credits import CREDITS_LOCK_KEY
from desktop import db_init, tls_trust
from desktop.machine_tier import memory_limit_kib
from desktop.p2p import diag_events, record_sig as rs
from desktop.p2p.lan_address import AddressWatch, default_source
from uuid_utils import IDENTITY_RULE

logger = logging.getLogger(__name__)

BUNDLE_INFO_PATH = Path(__file__).resolve().parent / "seed" / "bundle.json"
DOWNLOAD_TIMEOUT_S = 60
# Items a call of the gate gets: 50 segment bundles are ~600 segments, ~12 MiB
# decoded (seed v4: 6 244 segments whole took the import ~100 MiB of floats).
CHUNK_TRACKS = 50
_READ_CHARS = 1 << 20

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
     "INSERT INTO artists (id, name, raw_name, name_latin, artist_type, gender, bio_gender, "
     "carried_gender, is_vocalist) VALUES %s ON CONFLICT DO NOTHING",
     # a bundle's `mb_gender` is MusicBrainz's word where its exporter held
     # one (seed_export, since 2026-12-10), kept apart from the bio's reading
     # until this node holds its own rows; one made before carries the
     # exporter's bio reading in `gender` alone, kept as a bio's word, which
     # never travels on — but a 'mixed', which only the old rule's "they"
     # wrote (migration 105 clears the node's own the same way). Applied as
     # artist_mbids binds (apply_mb_artist_facts)
     "(%s::uuid, %s, %s, %s, %s::artist_type, "
     "(CASE WHEN %s::text IS NULL AND %s = 'mixed' THEN 'unknown' ELSE %s END)::artist_gender, "
     "CASE WHEN %s::text IS NULL THEN NULLIF(NULLIF(%s, 'unknown'), 'mixed')::artist_gender END, "
     "NULLIF(%s, 'unknown')::artist_gender, %s::artist_vocalist)",
     ("id", "name", "raw_name", "name_latin", "artist_type", "mb_gender", "gender", "gender",
      "mb_gender", "gender", "mb_gender", "is_vocalist")),
    # a bundle made before an album's kind travelled carries none: no album
    # in it is an artist's loose tracks (SINGLES-1). An artist's loose tracks
    # hold no group (chk_albums_loose_ungrouped): one a bundle names with them
    # is another node's word, dropped, never the batch refused
    ("albums",
     """INSERT INTO albums (id, title, title_latin, release_year, label, catalog_number,
                            total_tracks, musicbrainz_id, mb_match_confidence, cover_url, loose,
                            imported)
        VALUES %s ON CONFLICT DO NOTHING""",
     "(%s::uuid, %s, %s, %s, %s, %s, %s, "
     "CASE WHEN %s::boolean THEN NULL ELSE %s::uuid END, "
     "CASE WHEN %s::boolean THEN NULL ELSE %s::mb_match_confidence END, %s, "
     "coalesce(%s::boolean, FALSE), TRUE)",
     ("id", "title", "title_latin", "release_year", "label", "catalog_number", "total_tracks",
      "loose", "musicbrainz_id", "loose", "mb_match_confidence", "cover_url", "loose")),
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
    cannot be had right now — the caller skips, and the next start tries
    again: sooner where the network was what failed (_unreached)."""
    global _unreached, _fetched_from
    _unreached, _fetched_from = False, default_source()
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
            # A connection closed early ends the body with no error
            if out.tell() < info["size"]:
                raise ConnectionError(f"cut at {out.tell()} of {info['size']} bytes")
        if _sha256(Path(tmp.name)) != info["sha256"]:
            logger.error("seed: the downloaded bundle does not match the digest in "
                         "bundle.json — discarded")
            return None
        os.replace(tmp.name, path)
        return path
    except OSError as e:          # urllib's URLError is one, as is a full disk
        _unreached = _is_networks(e)
        logger.warning("seed: download failed, will retry %s: %s",
                       "once the network answers, or next start" if _unreached else "next start", e)
        return None
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


def _is_networks(e: OSError) -> bool:
    """Whether a fetch failed for want of a network: no name, no route, no
    answer, a cut or timed-out transfer — never the server's own refusal, nor
    this machine's disk."""
    return (isinstance(e, (urllib.error.URLError, ConnectionError, TimeoutError))
            and not isinstance(e, urllib.error.HTTPError))


class BundleError(ValueError):
    """The bundle is not the JSON its digest promised; the message names the
    byte of its uncompressed text where it broke."""


_DECODER = json.JSONDecoder()
_SPACE = " \t\n\r"
# How near the text's end a decoding failure may be mended by more text: the
# longest JSON token cut short fails at most this far before its end (a
# `\uXXXX` escape, `false`, an exponent's `e+`).
_MENDABLE = 16


class _Reader:
    """The bundle's uncompressed text, _READ_CHARS bytes at a time: the
    buffer from the value being read on, and the byte its start is at."""

    def __init__(self, fh):
        self._fh = fh
        self._utf8 = codecs.getincrementaldecoder("utf-8")()
        self._raw = 0              # bytes read from the stream
        self._base = 0             # the byte buf[0] is at
        self.buf, self.pos, self.eof = "", 0, False

    def byte(self, pos: int | None = None) -> int:
        """The byte of the uncompressed bundle at the buffer's `pos`."""
        return self._base + len(self.buf[:self.pos if pos is None else pos].encode("utf-8"))

    def _more(self) -> None:
        try:
            data = self._fh.read(_READ_CHARS)
            text = self._utf8.decode(data, final=not data)
        except UnicodeDecodeError as e:
            raise BundleError(f"the bundle is not UTF-8 at byte {self._raw + e.start}") from None
        except (EOFError, OSError, zlib.error) as e:   # a cut or corrupt gzip stream
            raise BundleError(f"the bundle's gzip stream breaks after byte {self._raw} of its text: "
                              f"{e}") from None
        self._raw += len(data)
        self.eof = not data
        self._base = self.byte()
        self.buf, self.pos = self.buf[self.pos:] + text, 0

    def peek(self) -> str:
        """The next character that is not white space, not consumed."""
        while True:
            while self.pos < len(self.buf) and self.buf[self.pos] in _SPACE:
                self.pos += 1
            if self.pos < len(self.buf):
                return self.buf[self.pos]
            if self.eof:
                raise BundleError(f"the bundle ends early, at byte {self.byte()}")
            self._more()

    def take(self, expected: str) -> str:
        """The next character, one of `expected`."""
        got = self.peek()
        if got not in expected:
            raise BundleError(f"{' or '.join(map(repr, expected))} expected at byte {self.byte()}, "
                              f"{got!r} found")
        self.pos += 1
        return got

    def value(self):
        """The next JSON value, decoded whole. Read again with more text when
        it ends where the text read so far does (a number cut in two
        decodes), or fails where more text could mend it: in a string not
        closed yet, or within _MENDABLE characters of the text's end (an
        escape, a literal, a number's exponent cut short). A number is read
        again too when it ends within _MENDABLE characters of the text's end:
        raw_decode takes the longest number it can, so `1.5e` cut from `3`
        decodes as 1.5. Any other failure, or one at the bundle's end, is the
        bundle's."""
        self.peek()
        while True:
            try:
                value, end = _DECODER.raw_decode(self.buf, self.pos)
            except json.JSONDecodeError as e:
                if self.eof or (len(self.buf) - e.pos >= _MENDABLE
                                and not e.msg.startswith("Unterminated string")):
                    raise BundleError(f"{e.msg.removesuffix(' at')} at byte {self.byte(e.pos)}") from None
            else:
                cut = (end + _MENDABLE > len(self.buf) if isinstance(value, (int, float))
                       and not isinstance(value, bool) else end == len(self.buf))
                if self.eof or not cut:
                    self.pos = end
                    return value
            self._more()

    def end(self) -> None:
        """Nothing but white space is left."""
        while True:
            while self.pos < len(self.buf) and self.buf[self.pos] in _SPACE:
                self.pos += 1
            if self.pos < len(self.buf):
                raise BundleError(f"the bundle goes on after its end, at byte {self.byte()}: "
                                  f"{self.buf[self.pos]!r}")
            if self.eof:
                return
            self._more()


def _walk(reader: _Reader, descends, path: tuple = ()):
    """(path, value) of the JSON value at `reader`, in the text's order: a
    container whose path `descends` is stepped into — an object's members
    walked under path + (key,), an array's elements yielded under the
    array's own path — and every other value decoded whole."""
    opening = reader.peek()
    if opening not in "{[" or not descends(path):
        yield path, reader.value()
        return
    reader.pos += 1
    closing = "}" if opening == "{" else "]"
    if reader.peek() == closing:
        reader.pos += 1
        return
    while True:
        if opening == "{":
            if reader.peek() != '"':
                raise BundleError(f"a member's name expected at byte {reader.byte()}")
            key = reader.value()
            reader.take(":")
            yield from _walk(reader, descends, path + (key,))
        else:
            yield path, reader.value()
        if reader.take("," + closing) == closing:
            return


def _bundle_descends(path: tuple) -> bool:
    """The bundle's root, its analysis half, each category's envelope and
    its items: what is read a value at a time. The structural half and the
    head are values whole."""
    return (path in ((), ("analysis",))
            or (len(path) == 2 and path[0] == "analysis")
            or (len(path) == 3 and path[0] == "analysis" and path[2] == "items"))


def _walk_bundle(path: Path):
    with gzip.open(path, "rb") as fh:
        reader = _Reader(fh)
        yield from _walk(reader, _bundle_descends)
        reader.end()


def _read_head(path: Path) -> dict:
    """Pass 1: the bundle's top-level values (its head and its structural
    half, as they are), and each analysis category's batches and number of
    items. Every item is read and dropped: the whole bundle is parsed before
    anything of it lands, so one that breaks anywhere is refused whole."""
    head: dict = {"analysis": {}}
    for where, value in _walk_bundle(path):
        if where[0] != "analysis":
            head[where[0]] = value
        elif len(where) == 3:
            envelope = head["analysis"].setdefault(where[1], {"batches": {}, "items": 0})
            if where[2] == "items":
                envelope["items"] += 1
            elif where[2] == "batches":
                envelope["batches"] = value
    return head


def _analysis_chunks(path: Path, categories, size: int):
    """Pass 2: (category, items) of each of `categories`, `size` items at a
    time, in the bundle's order; every other category is read past."""
    chunk, of = [], None
    for where, item in _walk_bundle(path):
        if len(where) != 3 or where[0] != "analysis" or where[2] != "items" or where[1] not in categories:
            continue
        if where[1] != of and chunk:
            yield of, chunk
            chunk = []
        of = where[1]
        chunk.append(item)
        if len(chunk) == size:
            yield of, chunk
            chunk = []
    if chunk:
        yield of, chunk


def phantom_layer_off(conn) -> bool:
    """True only when the owner EXPLICITLY switched the phantom layer off —
    a missing row is the default (on), per settings._DEFAULTS."""
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM user_settings WHERE key = 'discovery.phantom_layer'")
        row = cur.fetchone()
    return row is not None and row[0] is False


# The groups of imported phantom rows (`:ids`, NULL every one) that no row
# with a copy holds: there the imported row stands for its group
# (discography.GROUP_ROW_ORDER) — editions are the folder rule's.
_IMPORTED_GROUPS_SQL = """
    SELECT DISTINCT i.musicbrainz_id::text FROM albums i
     WHERE i.imported AND i.musicbrainz_id IS NOT NULL
       AND (CAST(:ids AS uuid[]) IS NULL OR i.id = ANY(CAST(:ids AS uuid[])))
       AND NOT EXISTS (SELECT 1 FROM albums g JOIN album_variants av ON av.album_id = g.id
                        WHERE g.musicbrainz_id = i.musicbrainz_id)
"""


def fold_phantom_mints(db, album_ids=None) -> dict:
    """B-262: an imported phantom album takes the place of this node's own
    mint of the same release group, by the one rule of a group's rows
    (discography.fold_group_rows) over the groups of the imported rows
    `album_ids` (None: every imported row) that no copy holds — the mint
    folded into the imported row, its slots dropped where the imported row
    holds a tracklist (B-267 (a)), a group two authors' rows hold left as it
    is. The imported row keeps: it is its author's, and the records that
    came with it name its tracks; the mint is this node's own derivation,
    made again. The result is the state of a node whose seed landed before
    its first mint. On `db`'s transaction; the caller commits."""
    from sqlalchemy import text
    from discography import fold_group_rows
    ids = None if album_ids is None else sorted({str(a) for a in album_ids})
    if ids == []:
        return {"pairs": 0, "slots_dropped": 0, "tracks_removed": 0}
    return fold_group_rows(db, [r[0] for r in db.execute(text(_IMPORTED_GROUPS_SQL), {"ids": ids})])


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


def _without_ai(structural: dict, ai: set) -> dict:
    """The rows as they land: another node's AI canon verdict never does
    (B-256, B-433) — its 'ai' artist_mbids row, an album credit naming that
    MBID for that artist, and what MusicBrainz says of the artist the
    verdict names: its type and gender word, read over all its bindings at
    once (seed_export.structural_sections, which writes none of them)."""
    if not ai:
        return structural
    judged = {artist for artist, _mbid in ai}
    return {**structural,
            "artist_mbids": [r for r in structural.get("artist_mbids") or [] if r.get("confidence") != "ai"],
            "album_artists": [{**r, "mbid": None} if (r.get("artist_id"), r.get("mbid")) in ai else r
                              for r in structural.get("album_artists") or []],
            "artists": [{**r, "gender": "unknown", "mb_gender": "unknown",
                         "artist_type": ("collaboration" if r.get("artist_type") == "collaboration"
                                         else "unknown")} if r.get("id") in judged else r
                        for r in structural.get("artists") or []]}


def insert_structural(conn, structural: dict, fold: bool = True,
                      whole_picks: bool = False, ai: frozenset = frozenset()) -> list:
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
    pick's tracklist is the bundle's, written whole (_clear_pick_places).

    `ai`: the exporter's AI canon verdicts, the (artist, MBID) pairs its
    artist_mbids rows bind at 'ai' (a node at 0.3.12 or before exports
    them), that a caller read before these rows — the share import reads its file's in its first
    pass, since an album's credit comes before the artist_mbids section;
    those `structural` itself carries are read here (_without_ai)."""
    from canon.identity import ORPHAN_TRACK_SQL
    structural = _without_ai(structural, set(ai) | {
        (r.get("artist_id"), r.get("mbid")) for r in structural.get("artist_mbids") or []
        if r.get("confidence") == "ai"})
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
    credit stays the one, and where it has a file here, all its credits as
    they are). The seed of before a slot changed its track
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
            # a track with a file here keeps the credits its file and the canon
            # gave it: the merge would bring the other's
            cur.execute("DELETE FROM track_artists WHERE track_id = %s::uuid AND EXISTS "
                        "(SELECT 1 FROM owned_files f WHERE f.track_id = %s::uuid)", [old, new])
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


def _check_completeness(conn, structural: dict, entities: dict) -> dict:
    """Per-category {expected, present}; expected = the distinct entities of
    the items the import handed the gate (`entities`, by category), or the
    rows for the structural anchors."""
    out = {}
    pick_ids = [p["album_id"] for p in structural["seed_picks"]]
    out["seed_picks"] = {
        "expected": len(pick_ids),
        "present": _count_present(
            conn, "SELECT COUNT(*) FROM seed_picks WHERE album_id = ANY(%s::uuid[])",
            pick_ids),
    }
    out["albums"] = {
        "expected": len(structural["albums"]),
        "present": _count_present(
            conn, "SELECT COUNT(*) FROM albums WHERE id = ANY(%s::uuid[])",
            [a["id"] for a in structural["albums"]]),
    }
    for category, keys in entities.items():
        out[category] = {
            "expected": len(keys),
            "present": _count_present(conn, _PRESENCE_SQL[category][0], sorted(keys)),
        }
    return out


def _readable_categories(head: dict) -> dict:
    """The bundle's analysis categories this release's gate verifies, each
    with its batches. One whose stated record version is not this release's
    is skipped whole and said once — its records would each fail a gate that
    rebuilds their seals in another grammar."""
    stated = head.get("record_versions")
    said = ", ".join(f"{c} v{v}" for c, v in (stated or _UNSTATED_RECORDS).items())
    if stated is None:
        logger.info("seed: bundle v%s states no record versions — read as seed v4's: %s",
                    head.get("version"), said)
        stated = _UNSTATED_RECORDS
    else:
        logger.info("seed: bundle v%s carries %s, bindings by matchers up to v%s",
                    head.get("version"), said, head.get("matcher_version"))
    readable = {}
    for category in _ANALYSIS_CATEGORIES:
        if category not in head["analysis"]:
            continue
        if stated.get(category) != RECORD_VERSIONS[category]:
            logger.info("seed: the bundle's %s are records of v%s and this release verifies v%d — "
                        "skipped; a bundle built under this release brings them",
                        category, stated.get(category), RECORD_VERSIONS[category])
            continue
        readable[category] = head["analysis"][category]["batches"]
    return readable


def _import_bundle(conn, db_dsn: str, path: Path) -> dict:
    """The bundle at `path` landed: pass 1 (the head, the structural half),
    the structural rows, then pass 2 into the gate a chunk at a time, and
    the completeness check. Returns {"complete": bool, ...}."""
    try:
        head = _read_head(path)
    except BundleError as e:
        logger.error("seed: %s — the bundle is refused, nothing of it lands; the next start tries again", e)
        return {"complete": False, "error": str(e)[:500]}

    if head.get("identity_rule") != IDENTITY_RULE:
        logger.error(
            "seed: bundle identity rule v%s does not match this node's v%s — "
            "skipping; the fix is re-exporting the bundle on the current rule",
            head.get("identity_rule"), IDENTITY_RULE)
        return {"complete": False, "skipped": "identity_rule_mismatch"}

    out: dict = {"complete": False}
    try:
        insert_structural(conn, head["structural"], whole_picks=True)
    except (psycopg2.Error, sqlalchemy.exc.DBAPIError) as e:
        conn.rollback()
        logger.error("seed: structural import failed, will retry next start: %s", e)
        out["error"] = str(e)[:500]
        return out

    readable = _readable_categories(head)
    # A bundle stating a matcher above this release's has its bindings of
    # such a matcher skipped, said once: the importer refuses each
    # (_import_track_mbids), and the import would never complete.
    newer_matcher = head.get("matcher_version", 0) > rs.MATCHER_VERSION
    unmade = 0
    entities: dict = {category: set() for category in readable}

    from desktop.sync_client import SyncClient
    client = SyncClient(api_client=None, db_dsn=db_dsn)
    try:
        for category, items in _analysis_chunks(path, readable, CHUNK_TRACKS):
            if category == "track_mbids" and newer_matcher:
                made = [i for i in items if i["matcher_version"] <= rs.MATCHER_VERSION]
                unmade += len(items) - len(made)
                items = made
            key = _PRESENCE_SQL[category][1]
            entities[category].update(item[key] for item in items)
            if items:
                # _import_items verifies every seal, honors first-hand
                # precedence and commits per chunk — a failure leaves the
                # chunks before it landed and the import short, retried
                # at the next start.
                client._import_items(category, {"category": category, "items": items,
                                                "batches": readable[category]})
    except BundleError as e:
        logger.error("seed: %s — the import stops here; the next start tries again", e)
        out["error"] = str(e)[:500]
        return out
    finally:
        client._close_conn()
    if unmade:
        logger.info("seed: %d of the bundle's %d bindings are by a matcher above this release's v%d — "
                    "skipped", unmade, head["analysis"]["track_mbids"]["items"], rs.MATCHER_VERSION)

    counts = _check_completeness(conn, head["structural"], entities)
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


# -- The attempt on record (seed_attempts) ---------------------------------

# An import while the node serves — the owner's Load again, or the streaming
# library switched on — one at a time in this process; a start's import runs
# before anything serves.
_running = threading.Lock()


def _release() -> str | None:
    """The release this tree states (desktop/build_common.py), None for
    none."""
    from desktop import updater
    version = updater.installer_version()
    return ".".join(map(str, version)) if version != (0, 0, 0) else None


def attempt(conn, version: int) -> dict | None:
    """The bundle `version`'s attempt on record: {started_at, ended_at,
    outcome, attempts, release, memory_mib, by_owner}, None when never
    tried."""
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""SELECT started_at, ended_at, outcome::text AS outcome, attempts, release,
                              memory_mib, by_owner
                         FROM seed_attempts WHERE version = %s""", (version,))
        return cur.fetchone()


def _held_back(conn, version: int) -> bool:
    """Whether a start leaves the import alone: its attempt on record is
    open — the process that began it never closed it — and this start runs
    the release it began under. Said when so: the log, and support's event.
    Under another release it runs once more (a release can have changed
    what cut it off; it never runs twice under the same one)."""
    row = attempt(conn, version)
    if row is None or row["ended_at"] is not None:
        return False
    release = _release()
    if release is not None and release != row["release"]:
        logger.warning("seed: the import of bundle v%d that began %s under %s never ended — "
                       "tried once under %s", version, row["started_at"].isoformat(timespec="seconds"),
                       row["release"], release)
        return False
    logger.warning("seed: the import of bundle v%d that began %s never ended (attempt %d, release %s, "
                   "%s MiB) — not run at this start; the owner's Load again runs it, or the first "
                   "start under another release", version,
                   row["started_at"].isoformat(timespec="seconds"), row["attempts"], row["release"],
                   row["memory_mib"])
    diag_events.record(conn, "migration.waiting", {
        "step": f"seed_v{version}", "why": "interrupted", "attempts": row["attempts"],
        "release": row["release"], "memory_mib": row["memory_mib"]})
    return True


def _open_attempt(conn, version: int, by_owner: bool) -> None:
    """The attempt on record, open, committed before the bundle is read."""
    kib = memory_limit_kib()
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO seed_attempts (version, started_at, attempts, release, memory_mib, by_owner)
            VALUES (%(v)s, now(), 1, %(r)s, %(m)s, %(o)s)
            ON CONFLICT (version) DO UPDATE
               SET started_at = now(), ended_at = NULL, outcome = NULL,
                   attempts = seed_attempts.attempts + 1, release = EXCLUDED.release,
                   memory_mib = EXCLUDED.memory_mib, by_owner = EXCLUDED.by_owner""",
                    {"v": version, "r": _release(), "m": kib // 1024 if kib else None, "o": by_owner})
        cur.execute("NOTIFY sautium_notices")
    conn.commit()


def _close_attempt(conn, version: int, complete: bool) -> None:
    """The attempt closed; a complete one with its marker, in one commit."""
    with conn.cursor() as cur:
        cur.execute("UPDATE seed_attempts SET ended_at = now(), outcome = %s WHERE version = %s",
                    ("complete" if complete else "incomplete", version))
        if complete:
            cur.execute(f"INSERT INTO {db_init.MIGRATIONS_TABLE} (filename, applied_at) "
                        "VALUES (%s, clock_timestamp()) ON CONFLICT (filename) DO NOTHING", (f"seed_v{version}",))
        cur.execute("NOTIFY sautium_notices")
    conn.commit()


def apply_seed(conn, db_dsn: str, info: dict, by_owner: bool = False) -> dict:
    """Import the bundle `info` describes, as an attempt on record; a
    complete one writes the `seed_v{N}` marker. A start's (`by_owner`
    False) leaves an attempt cut off under its release alone
    (_held_back). Returns {"complete": bool, ...}."""
    # Before the bundle is fetched: a node whose streaming library is off
    # (a small board from its birth) downloads none of it
    if phantom_layer_off(conn):
        logger.info("seed: discovery.phantom_layer is explicitly off — skipping")
        return {"complete": False, "skipped": "phantom_layer_off"}
    if not by_owner and _held_back(conn, info["version"]):
        return {"complete": False, "skipped": "interrupted"}

    path = ensure_bundle(info)
    if path is None:
        return {"complete": False, "skipped": "bundle_unavailable"}

    _open_attempt(conn, info["version"], by_owner)
    # An error is the import's to close, as incomplete; a kill never runs
    # this, and an attempt left open is what says it
    try:
        out = _import_bundle(conn, db_dsn, path)
    except Exception as e:
        logger.exception("seed: the import of seed v%s failed", info["version"])
        conn.rollback()
        out = {"complete": False, "error": f"{type(e).__name__}: {e}"[:500]}
    _close_attempt(conn, info["version"], out["complete"])
    return out


def marked(conn, version: int) -> bool:
    return _has_marker(conn, f"seed_v{version}")


def _has_marker(conn, name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(f"SELECT 1 FROM {db_init.MIGRATIONS_TABLE} WHERE filename = %s", (name,))
        return cur.fetchone() is not None


def load_again(by_owner: bool = True) -> dict | None:
    """The current bundle imported now, in this process: the owner's Load
    again (`by_owner`, his attempt), or the streaming library switched on
    (the start's rule: an attempt cut off under this release stays behind
    its notice, apply_seed). None while one runs already."""
    info = bundle_info()
    if not _running.acquire(blocking=False):
        return None
    heard = _words
    try:
        # Under way from here, its download included: what offered it lets go
        _notify_notices()
        conn = psycopg2.connect(settings.database_url)
        try:
            if marked(conn, info["version"]):
                return {"complete": True, "skipped": "imported"}
            # as the start (db_migrate.apply_pending): a seed landed before
            # the records' cutover would be deleted by it
            if not _has_marker(conn, "analysis_records_v4"):
                return {"complete": False, "skipped": "records_cutover"}
            return apply_seed(conn, settings.database_url, info, by_owner=by_owner)
        finally:
            conn.close()
    finally:
        _running.release()
        _notify_notices()
        if _unreached and _words != heard:
            _try_again()                 # a word that came while this one was out


# -- An import that waits for the network -----------------------------------

# A first start before the network (a board that boots before its router, a
# laptop out of the Wi-Fi's reach) leaves the bundle unfetched. Its return is
# heard, never asked for: the machine's own word that it has an address again
# (follow_network), and what says the internet answers beyond it
# (internet_answers) — for an address can come before its names resolve, and
# a router before its line. Each word tries the import once more, by the
# start's rule (load_again with `by_owner` False).

_unreached = False                      # the last fetch met no network
_fetched_from: str | None = None        # the default route's address as it began, None with none
_words = 0                              # of the network's return, heard so far
_words_lock = threading.Lock()
_ear: AddressWatch | None = None        # while this process hears its machine's addresses


def _try_again() -> None:
    threading.Thread(target=load_again, kwargs={"by_owner": False}, daemon=True, name="seed-import").start()


def internet_answers() -> None:
    """A word that the network is there: the machine's address; the DHT filled
    from nodes that answered, as it starts or once the network is there; the
    master's stream connected, whenever it does, on a node with an account (in
    launcher mode the launcher's process hears those two: NOTIFY
    sautium_internet). An import whose fetch met none is tried once more; one
    in flight ends first, and looks for the words that came meanwhile
    (load_again)."""
    global _words
    import dump_job
    dump_job.network_answers()          # a dump's download that waits for its mirror
    with _words_lock:
        _words += 1
    if _unreached:
        _try_again()


def network_wanted() -> bool:
    """Whether this start has a network to wait for: a bundle not in yet, in a
    process that hears its machine's addresses — in a container on Docker's own
    network only the container's are heard, which never move (lan_address)."""
    from claude_code_runner import IN_DOCKER
    info = bundle_info()
    if info is None or (IN_DOCKER and not settings.sautium_host_network):
        return False
    from db_pool import get_conn
    with get_conn() as conn:
        return not marked(conn, info["version"])


async def follow_network() -> None:
    """The machine's addresses heard for this process's life (main's task,
    where network_wanted)."""
    global _ear

    async def opened(address: str | None) -> None:
        global _ear
        _ear = watch
        # The start's fetch came before the ear: an address that came between
        if address not in (None, _fetched_from):
            internet_answers()

    async def moved(_old: str | None, address: str | None) -> None:
        if address is not None:
            internet_answers()
        elif _unreached:
            await asyncio.to_thread(_notify_notices)        # what stands is said anew

    watch = AddressWatch(moved, on_open=opened)
    try:
        await watch.run()
    finally:
        _ear = None


def _waits_for_network() -> bool:
    """Whether the import tries again by itself, for certain: its fetch met no
    network, this machine has none, and its return is heard here."""
    return _unreached and _ear is not None and _ear.address is None


def standing() -> str | None:
    """Where the curated albums stand on this node: "here", "loading",
    "waiting" (for the machine's network, whose return brings them:
    _waits_for_network), "missing" (no import began: their bundle is not
    here, and only a start or the person fetches it for certain), "stopped"
    (one began and did not bring them all) — None where none are due: a tree
    with no seed, the streaming library off."""
    info = bundle_info()
    if info is None:
        return None
    if _running.locked():
        return "loading"
    from db_pool import get_conn
    with get_conn() as conn:
        if marked(conn, info["version"]):
            return "here"
        if phantom_layer_off(conn):
            return None
        row = attempt(conn, info["version"])
        # An attempt a kill left open is the owner's alone to run again
        if _waits_for_network() and (row is None or row["ended_at"] is not None):
            return "waiting"
        return "missing" if row is None else "stopped"


def _notify_notices() -> None:
    from db_pool import db_execute
    db_execute("NOTIFY sautium_notices")


def notice() -> dict | None:
    """The owner's notice `seed.interrupted` (routers/settings._notice_items):
    the current bundle's attempt on record is open while none runs here (a
    start's own import ends before anything serves), the streaming library
    on. Its onset is the attempt's start."""
    info = bundle_info()
    if info is None or _running.locked():
        return None
    from db_pool import get_conn
    with get_conn() as conn:
        if phantom_layer_off(conn):
            return None
        row = attempt(conn, info["version"])
    if row is None or row["ended_at"] is not None:
        return None
    return {"key": "seed.interrupted", "kind": "warning", "domain": "streaming",
            "since": row["started_at"].isoformat(), "until": None,
            "data": {"attempts": row["attempts"], "memory_mib": row["memory_mib"]}}
