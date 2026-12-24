"""Share export / import — Product B of docs/design/BACKUP.md.

"A dump another collector can merge" already exists as a wire format: the
sync payload. This module writes it to a file and reads it back through the
same gate a P2P pull or a carry push goes through (desktop.sync_client), so
the file invents no format and gets no second importer. The seed bundle
(backend/seed_export.py, seed_import.py) is one instance of the same
builders; it stays a caller.

The file — `sautium-export-<node>-<date>.jsonl.gz` — is gzip'd JSON LINES,
not one JSON document: an "everything I own" export of a 40k-track library
is ~1.7 GB of segment bundles, and a single document would have to be held
whole in memory on both ends. Lines, in order:

    {"format": "sautium-export", "version": 1, "identity_rule": N,
     "exporter": {"pubkey", "username", "created_at", "app"}, "scope": {…}}
    {"section": "<structural table>", "rows": [...]}     FK order
    {"envelope": "<category>", "data": {…}}
    {"summary": {"albums", "tracks", "artists", "analysed_tracks", "items"}}
    {"end": true, "sha256": "<every byte above>", "signature": "<hex>"}

The signature is the exporter's node key over the running digest, so a
recipient knows who packed the file and that nothing was cut or edited; the
records inside carry their own seals, which the gate verifies one by one.
Import is two passes on purpose: the first hashes the whole file and checks
the trailer, the second applies — a streamed import can take nothing back,
so nothing is applied from a file that has not passed whole.

Content: the structural rows the records need (like the seed: albums,
tracklists, credits, genres, descriptions), then EVERY sealed analysis
record the node holds per sync category — segments, audio features,
instruments, track↔recording bindings; its own and what it received, each
under its author's seal, exactly what the node serves on the network (so
not a grid of a model other than record_sig.SEGMENT_MODEL_UUID, since
2026-12-21). The
envelopes carry their records in each kind's format (record_sig), so a file
written before the records' cutover of 2026-11-10 still reads: its segments
import, its v3 features fail the gate. "What I
know" is more than "what I analysed", and the seals keep authorship
straight whoever carries the file (Valerii, 2026-09-14). Nothing Last.fm
answered is in the file (bios, tags, similars, stats, genre descriptions):
that layer is node-local since 2026-09-19 — Last.fm's API terms do not
allow redistribution — which is why a v1 file, which carried it, is
refused. Scope: every album
with sealed audio analysis here (own, seeded or synced — a streaming-only
node's whole enrichment), the carry gates — albums this node owns a file
of, or is engaged with (a completed listen) — or an explicit artist / album
list; never the minted catalog itself.

Import has two modes. The default adds what the file names — new artists,
albums and tracks land as phantoms (no files) so their records have
something to attach to, like the seed and a carry push. `existing_only`
enriches what the node already has: no new artist, album or track row is
created, link rows and records land only where every entity they reference
already exists,
the rest of the file is dropped. The plan reports how much of the file the
node already holds, so the choice is an informed one.

The signature says who packed the file, never that what it says is so (since
2026-12-23, SERVICES-1). In both modes an entity whose id is not the one its
name makes (uuid_utils) is left out with the rows that name it, and music
with a file here keeps what this node's files and canon gave it: no credit
and no tracklist row of the file lands on it, nor an MBID on an artist of
such music (_own_word_stands). What a file may hold is bounded
(LINE_MAX_BYTES, ROWS_MAX).
"""

import gzip
import hashlib
import itertools
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, List, Optional

import psycopg2

from desktop.p2p import sync_queries as sq
from sql_queries import ARTIST_OWNED
from uuid_utils import IDENTITY_RULE, album_uuid, artist_uuid, genre_uuid, track_uuid

logger = logging.getLogger(__name__)

FORMAT = "sautium-export"
VERSION = 2
FILE_SUFFIX = ".jsonl.gz"
SIGN_PREFIX = b"sautium-export:v1:"
ROWS_PER_LINE = 500
# What a line holds, uncompressed: as written, whole records up to a network
# answer's bytes; as read, enough for the 500 tracks a line was given by count
# alone until 2026-12-23 (75 MB of songs), whose length nothing bounded.
LINE_BYTES = sq.PULL_ANSWER_MAX_BYTES
LINE_MAX_BYTES = 128 * 1024 * 1024
# The values of one line, by its marks: a bare `{}` costs Python some twenty
# times its bytes, a vector is one string (160 000 marks are the most in a
# line of a real file, its tracks' segments).
LINE_MAX_VALUES = 2_000_000
# The structural rows of one file: the first pass holds a name for each
# entity (a real library's file of 107 826 tracks has 437 000 rows), none
# longer than its column takes.
ROWS_MAX = 3_000_000
NAME_MAX = 500
SCOPES = ("analysed", "engaged", "owned", "artists", "albums")

ProgressFn = Callable[..., None]


class ShareError(Exception):
    """Anything that stops an export or an import; the message is for the user."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_line(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=str) + "\n"


# ---------------------------------------------------------------------------
# The file: writer and reader (DB-free)
# ---------------------------------------------------------------------------

class ExportWriter:
    """Lines into an open text stream; every byte before the trailer goes into
    the digest the trailer signs."""

    def __init__(self, fp, header: dict, sign: Callable[[bytes], bytes], form: str = FORMAT):
        self._fp = fp
        self._sign = sign
        self._hash = hashlib.sha256()
        self.lines = 0
        self._write({**header, "format": form, "version": VERSION,
                     "identity_rule": IDENTITY_RULE})

    def _write(self, obj) -> None:
        line = _json_line(obj)
        self._hash.update(line.encode("utf-8"))
        self._fp.write(line)
        self.lines += 1

    def section(self, name: str, rows) -> None:
        for i in range(0, len(rows), ROWS_PER_LINE):
            self._write({"section": name, "rows": rows[i:i + ROWS_PER_LINE]})
        if not rows:
            self._write({"section": name, "rows": []})

    def envelope(self, category: str, data: dict) -> None:
        part, size = [], 0
        for item in data["items"]:
            weight = len(_json_line(item).encode("utf-8"))
            if part and size + weight > LINE_BYTES:
                self._write({"envelope": category, "data": {**data, "items": part}})
                part, size = [], 0
            part.append(item)
            size += weight
        self._write({"envelope": category, "data": {**data, "items": part}})

    def finish(self, summary: dict) -> dict:
        self._write({"summary": summary})
        digest = self._hash.digest()
        trailer = {"end": True, "sha256": digest.hex(),
                   "signature": self._sign(SIGN_PREFIX + digest).hex()}
        self._fp.write(_json_line(trailer))
        self.lines += 1
        return trailer


def _verify_signature(pubkey_hex: str, digest: bytes, signature_hex: str) -> bool:
    from desktop.node_identity import verify_signature
    try:
        return verify_signature(SIGN_PREFIX + digest, bytes.fromhex(signature_hex), pubkey_hex)
    except (ValueError, TypeError):
        return False


def read_export(path: Path, form: str = FORMAT) -> Iterator[dict]:
    """Yield the header, every body line, then the summary; verify the
    trailer against the running digest and the header's key before the
    summary is handed out. Raises ShareError on any defect — a file that
    stops before its trailer is truncated, one whose bytes do not match the
    signed digest was edited, a line longer than LINE_MAX_BYTES is not read
    to its end, and one of more than LINE_MAX_VALUES is not parsed."""
    digest = hashlib.sha256()
    header = None
    ended = False
    with gzip.open(path, "rb") as fp:
        while raw := fp.readline(LINE_MAX_BYTES + 1):
            if ended:
                raise ShareError("data after the trailer")
            if len(raw) > LINE_MAX_BYTES or sum(raw.count(mark) for mark in (b",", b"[", b"{")) > LINE_MAX_VALUES:
                raise ShareError("a line of the file is longer than Sautium reads; if an older "
                                 "Sautium packed it, have it packed again by the current one")
            try:
                obj = json.loads(raw.decode("utf-8"))
            except ValueError:
                raise ShareError("not a Sautium export (a line is not JSON)")
            if header is None:
                if obj.get("format") != form:
                    raise ShareError("not a Sautium export file" if form == FORMAT else f"not a {form} file")
                if obj.get("version") != VERSION:
                    raise ShareError(f"export format v{obj.get('version')} — this Sautium "
                                     f"reads v{VERSION}; update first")
                if obj.get("identity_rule") != IDENTITY_RULE:
                    raise ShareError(f"the file was written under identity rule "
                                     f"v{obj.get('identity_rule')}, this node runs v{IDENTITY_RULE} "
                                     "— both sides must run the same Sautium")
                exporter = obj.get("exporter") or {}
                if not isinstance(exporter.get("pubkey"), str):
                    raise ShareError("the header names no exporter key")
                header = obj
            if obj.get("end") is True:
                if obj.get("sha256") != digest.hexdigest():
                    raise ShareError("the file was edited or damaged: its bytes do not "
                                     "match the digest the trailer signs")
                if not _verify_signature(header["exporter"]["pubkey"], digest.digest(),
                                         str(obj.get("signature", ""))):
                    raise ShareError("the trailer signature does not verify against the "
                                     "exporter's key")
                ended = True
                continue
            digest.update(raw)
            yield obj
    if header is None:
        raise ShareError("empty file")
    if not ended:
        raise ShareError("truncated: the file ends before its signed trailer")


_JOINED_MAX = 3             # artists of one credit: each order of them is tried


def _an_id(value) -> str:
    """An id as the first pass keeps it: no longer than a uuid."""
    if not isinstance(value, str) or len(value) > 36:
        raise ShareError("a row of the file has no id Sautium makes")
    return value


class _Names:
    """Which of the file's entities carry the id their name makes. An album's
    and a track's are made with the artist their primary credit names, which
    comes lines later, so the names wait for it; an album of several artists
    may be made with their names as one, as a scan reads a tag that joins them
    (_joined). What nothing in the file makes is misnamed, as is a row told
    twice in two ways, a name longer than NAME_MAX, and a kind that is no
    kind. An honest file has a few such albums: 55 of the 9 305 of a real
    library's file, no track, artist or genre of it. What made their ids is
    not known: with the titles they carry, no artist's name in the file and
    no joining of their own artists' does."""

    def __init__(self):
        self._artists: dict = {}
        self._minted = {"albums": {}, "tracks": {}}
        self._made = {"albums": set(), "tracks": set()}
        self._heads: dict = {}
        self._wrong = {t: set() for t in ("artists", "albums", "tracks", "genres")}
        self.rows = 0

    @staticmethod
    def _makes(uid, mint: Callable, *words) -> bool:
        return (all(isinstance(w, str) and len(w) <= NAME_MAX for w in words)
                and str(mint(*words)) == uid)

    @staticmethod
    def _said(section: str, row: dict) -> Optional[tuple]:
        """(title, kind) of an album's or a track's row, None for one no node
        writes: Python and PostgreSQL read `"false"` two ways."""
        title, kind = row.get("title"), row.get("loose" if section == "albums" else "occurrence")
        if kind is None:                                    # a file of before the column
            kind = False if section == "albums" else 1
        good = type(kind) is bool if section == "albums" else type(kind) is int and kind > 0
        return (title, kind) if good and isinstance(title, str) and len(title) <= NAME_MAX else None

    def _joined(self, uid: str) -> bool:
        """Whether an album's id is made with its artists' names as one credit:
        "A & B", "A / B" and "A, B" make the id "A B" does."""
        names = self._heads.get(uid, ())
        if not 2 <= len(names) <= _JOINED_MAX:
            return False
        title, loose = self._minted["albums"][uid]
        return any(str(album_uuid(title, " ".join(credit), loose)) == uid
                   for order in itertools.permutations(names)
                   for credit in (order, (*order[:-1], "and", order[-1])))

    def read(self, section: str, rows: list) -> None:
        self.rows += len(rows)
        if self.rows > ROWS_MAX:
            raise ShareError("the file holds more rows than Sautium imports")
        if section == "artists":
            for r in rows:
                uid = _an_id(r.get("id"))
                if self._makes(uid, artist_uuid, r.get("name")):
                    self._artists[uid] = r["name"]
                else:
                    self._wrong["artists"].add(uid)
        elif section == "genres":
            self._wrong["genres"].update(_an_id(r.get("id")) for r in rows
                                         if not self._makes(r.get("id"), genre_uuid, r.get("name")))
        elif section in self._minted:
            for r in rows:
                uid, said = _an_id(r.get("id")), self._said(section, r)
                if self._minted[section].setdefault(uid, said) != said or said is None:
                    self._wrong[section].add(uid)
        elif section in ("album_artists", "track_artists"):
            of, key = ("albums", "album_id") if section == "album_artists" else ("tracks", "track_id")
            for r in rows:
                uid, artist = r.get(key), self._artists.get(r.get("artist_id"))
                if (r.get("role") != "primary" or artist is None or uid in self._made[of]
                        or not self._minted[of].get(uid)):
                    continue
                title, kind = self._minted[of][uid]
                if self._makes(uid, lambda t, a: (album_uuid if of == "albums" else track_uuid)(t, a, kind),
                               title, artist):
                    self._made[of].add(uid)
                    self._heads.pop(uid, None)
                elif of == "albums":
                    heads = self._heads.setdefault(uid, [])
                    if len(heads) <= _JOINED_MAX and artist not in heads:
                        heads.append(artist)

    def misnamed(self) -> dict:
        self._made["albums"].update([uid for uid in self._heads if self._joined(uid)])
        self._heads.clear()
        return {**self._wrong, **{t: self._wrong[t] | (self._minted[t].keys() - self._made[t])
                                  for t in self._minted}}


def verify_export(path: Path, *, progress: Optional[ProgressFn] = None) -> dict:
    """Pass one: the whole file through read_export. Returns {"header",
    "summary", "size", "ids", "misnamed", "ai"} — the summary is what the
    import will do, the ids ({"artists", "albums", "tracks"} the structure
    names) are what the import checks against the local database, `misnamed`
    the ones that are not their names' (_Names), `ai` the exporter's
    AI canon verdicts, (artist, MBID) pairs its artist_mbids rows bind at
    'ai', which the import drops (seed_import._without_ai: a file of 0.3.12
    or before carries them, and an album's credit naming one comes before
    them); gathered here so a gigabyte file is decompressed once to
    plan and once to apply."""
    progress = progress or (lambda *_a, **_k: None)
    header = summary = None
    ids = {t: set() for t in _ENTITY_TABLES}
    names = _Names()
    ai: set = set()
    for i, obj in enumerate(read_export(path)):
        if i == 0:
            header = obj
        elif "summary" in obj:
            summary = obj["summary"]
        elif "section" in obj:
            names.read(obj["section"], obj["rows"])
            if obj["section"] in ids:
                ids[obj["section"]].update(r["id"] for r in obj["rows"])
            elif obj["section"] == "artist_mbids":
                ai |= {(_an_id(r.get("artist_id")), _an_id(r.get("mbid")))
                       for r in obj["rows"] if r.get("confidence") == "ai"}
        if i % 50 == 0:
            progress("verifying", lines=i)
    if summary is None:
        raise ShareError("the file has no summary line")
    return {"header": header, "summary": summary, "size": path.stat().st_size, "ids": ids,
            "misnamed": names.misnamed(), "ai": ai}


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------

_OWNED_ALBUMS = """
    SELECT DISTINCT av.album_id::text AS id
      FROM album_variants av JOIN owned_files mf ON mf.album_variant_id = av.id"""

_ENGAGED_ALBUMS = """
    SELECT al.id::text AS id FROM albums al
     WHERE EXISTS (SELECT 1 FROM album_variants av
                     JOIN owned_files mf ON mf.album_variant_id = av.id
                    WHERE av.album_id = al.id)
        OR EXISTS (SELECT 1 FROM album_tracks at2
                     JOIN listening_history lh ON lh.track_id = at2.track_id
                    WHERE at2.album_id = al.id AND lh.completed AND NOT lh.skipped)"""

# Every album with at least one track that carries sealed audio analysis
# here — own, seeded or synced —, on its tracklist or a file of its copy (an
# owned album's tracks are its files', with or without MusicBrainz's places).
# A streaming-only node owns nothing and may have listened to nothing, yet
# holds the seed's picks and whatever the network gave it; that is its
# enrichment, and this is the scope that exports it. Bounded by what has
# analysis, never the minted catalog.
_ANALYSED_ALBUMS = f"""
    SELECT DISTINCT x.album_id::text AS id
      FROM (SELECT at2.album_id, at2.track_id FROM album_tracks at2
            UNION ALL
            SELECT av.album_id, mf.track_id
              FROM album_variants av JOIN owned_files mf ON mf.album_variant_id = av.id) x
     WHERE x.track_id IN (
               SELECT e.track_id FROM embeddings e
                 JOIN embedding_segments es ON es.embedding_id = e.id
                WHERE es.signature IS NOT NULL AND {sq.served_model("e")}
               UNION
               SELECT af.track_id FROM audio_features af WHERE af.signature IS NOT NULL
               UNION
               SELECT ti.track_id FROM track_instruments ti WHERE ti.signature IS NOT NULL)"""

_BROAD_SCOPES = {"analysed": _ANALYSED_ALBUMS, "engaged": _ENGAGED_ALBUMS, "owned": _OWNED_ALBUMS}


def _travels(sql: str) -> str:
    """A scope's albums less the discography minted off the AI canon's link
    (sync_queries.AI_MINTED, B-433)."""
    return (f"SELECT s.id FROM ({sql}) s JOIN albums al ON al.id = s.id::uuid "
            f"WHERE NOT {sq.AI_MINTED.format(a='al')}")


def scope_counts(conn) -> dict:
    """How many albums each broad scope covers here — what the launcher's
    export dialog shows before anything runs, so an empty scope is a fact
    on screen, not a failure afterwards."""
    return {kind: int(sq.db_query(conn, f"SELECT count(*) AS n FROM ({_travels(sql)}) x")[0]["n"])
            for kind, sql in _BROAD_SCOPES.items()}


def resolve_artists(conn, names: List[str]) -> tuple[list[dict], list[str]]:
    """Names (or uuids) → artists rows; the names nothing matched come back
    so the caller can say so instead of silently exporting less."""
    found, missing = [], []
    for name in names:
        name = name.strip()
        if not name:
            continue
        rows = sq.db_query(conn, """
            SELECT id::text AS id, name FROM artists
             WHERE id::text = %(n)s OR lower(name) = lower(%(n)s)
                OR id IN (SELECT artist_id FROM artist_name_aliases
                           WHERE lower(alias_latin) = lower(%(n)s))
             ORDER BY (id::text = %(n)s) DESC, name LIMIT 5""", {"n": name})
        if rows:
            found.extend(rows)
        else:
            missing.append(name)
    return found, missing


def scope_albums(conn, kind: str, *, artists: Optional[List[str]] = None,
                 albums: Optional[List[str]] = None) -> tuple[list[str], dict]:
    """Album ids for a scope + the description the header carries."""
    if kind in _BROAD_SCOPES:
        rows = sq.db_query(conn, _travels(_BROAD_SCOPES[kind]) + " ORDER BY 1")
        return [r["id"] for r in rows], {"kind": kind}
    if kind == "artists":
        found, missing = resolve_artists(conn, artists or [])
        if missing:
            raise ShareError("no such artist here: " + ", ".join(missing))
        if not found:
            raise ShareError("name at least one artist")
        ids = [a["id"] for a in found]
        rows = sq.db_query(conn, _travels("""
            SELECT DISTINCT album_id::text AS id FROM (
                SELECT album_id FROM album_artists WHERE artist_id = ANY(%(a)s::uuid[])
                UNION
                SELECT at2.album_id FROM album_tracks at2
                  JOIN track_artists ta ON ta.track_id = at2.track_id
                 WHERE ta.artist_id = ANY(%(a)s::uuid[]) AND ta.source IS DISTINCT FROM 'tag'
                UNION
                SELECT av.album_id FROM album_variants av
                  JOIN owned_files mf ON mf.album_variant_id = av.id
                  JOIN track_artists ta ON ta.track_id = mf.track_id
                 WHERE ta.artist_id = ANY(%(a)s::uuid[]) AND ta.source IS DISTINCT FROM 'tag'
            ) u""") + " ORDER BY 1", {"a": ids})
        return [r["id"] for r in rows], {"kind": "artists",
                                          "artists": sorted({a["name"] for a in found})}
    if kind == "albums":
        ids = [a.strip() for a in (albums or []) if a.strip()]
        if not ids:
            raise ShareError("name at least one album id")
        rows = sq.db_query(conn, f"SELECT id::text AS id, NOT {sq.AI_MINTED.format(a='albums')} "
                                 "AS travels FROM albums WHERE id = ANY(%s::uuid[]) ORDER BY 1", [ids])
        missing = sorted(set(ids) - {r["id"] for r in rows})
        if missing:
            raise ShareError("no such album here: " + ", ".join(missing))
        rows = [r for r in rows if r["travels"]]
        return [r["id"] for r in rows], {"kind": "albums", "albums": len(rows)}
    raise ShareError(f"unknown scope {kind!r} (one of {', '.join(SCOPES)})")


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def export_filename(pubkey: str, when: Optional[datetime] = None) -> str:
    when = when or datetime.now(timezone.utc)
    return f"sautium-export-{pubkey[:12]}-{when.strftime('%Y-%m-%d')}{FILE_SUFFIX}"


def _unique_path(directory: Path, name: str) -> Path:
    path = directory / name
    if not path.exists():
        return path
    stem = name[:-len(FILE_SUFFIX)]
    return directory / f"{stem}-{datetime.now(timezone.utc).strftime('%H%M%S')}{FILE_SUFFIX}"


def export_file(conn, out_dir: Path, *, kind: str, exporter: dict,
                sign: Callable[[bytes], bytes], artists: Optional[List[str]] = None,
                albums: Optional[List[str]] = None, app: Optional[dict] = None,
                progress: Optional[ProgressFn] = None,
                cancel: Optional[threading.Event] = None) -> dict:
    """Write `<out_dir>/sautium-export-<node>-<date>.jsonl.gz` for the scope.
    Returns {"path", "size", "summary"}."""
    import seed_export

    progress = progress or (lambda *_a, **_k: None)
    cancel = cancel or threading.Event()

    def check_cancel() -> None:
        if cancel.is_set():
            raise ShareError("export cancelled")

    progress("scope")
    album_ids, scope = scope_albums(conn, kind, artists=artists, albums=albums)
    if not album_ids:
        raise ShareError("nothing to export: the scope holds no albums")
    track_ids, artist_ids = seed_export.collect_ids(conn, album_ids, copies=True)
    progress("scope", albums=len(album_ids), tracks=len(track_ids), artists=len(artist_ids))
    check_cancel()

    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = _unique_path(out_dir, export_filename(exporter["pubkey"]))
    part_path = final_path.with_name(final_path.name + ".part")
    items: dict = {}
    analysed: set = set()
    header = {"exporter": {**exporter, "created_at": _now_iso(), "app": app or {}},
              "scope": {**scope, "albums": len(album_ids), "tracks": len(track_ids),
                        "artists": len(artist_ids)}}
    try:
        with gzip.open(part_path, "wt", encoding="utf-8", newline="\n") as fp:
            writer = ExportWriter(fp, header, sign)
            for section, rows in seed_export.structural_sections(conn, album_ids, track_ids, artist_ids):
                check_cancel()
                writer.section(section, rows)
            done_tracks = 0
            for category, env in seed_export.envelope_chunks(conn, track_ids):
                check_cancel()
                if env["items"]:
                    writer.envelope(category, env)
                items[category] = items.get(category, 0) + len(env["items"])
                if category == "segments":
                    analysed.update(i["track_uuid"] for i in env["items"])
                    done_tracks = min(done_tracks + sq.PULL_MAX_UUIDS, len(track_ids))
                    progress("writing", tracks_done=done_tracks, tracks=len(track_ids))
            summary = {"albums": len(album_ids), "tracks": len(track_ids),
                       "artists": len(artist_ids), "analysed_tracks": len(analysed),
                       "items": items}
            writer.finish(summary)
        part_path.replace(final_path)
    except BaseException:
        part_path.unlink(missing_ok=True)
        raise
    size = final_path.stat().st_size
    logger.info("share export written: %s (%d bytes, %s)", final_path, size, summary)
    return {"path": final_path, "size": size, "summary": summary}


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

def carry_budget(conn) -> int:
    """`sync.carry_limit` — foreign tracks this node is willing to hold — or
    the shipped default when the row was never written."""
    rows = sq.db_query(conn, "SELECT value FROM user_settings WHERE key = 'sync.carry_limit'")
    if rows and rows[0]["value"] is not None:
        try:
            return int(rows[0]["value"])
        except (TypeError, ValueError):
            pass
    return sq.CARRY_DEFAULT_BUDGET


# Which local entity each structural row / record hangs off. A row lands in
# existing_only mode when every referenced entity is already here.
_ENTITY_TABLES = ("artists", "albums", "tracks")
_ROW_REFS = {
    "album_tracks": (("album_id", "albums"), ("track_id", "tracks")),
    "track_artists": (("track_id", "tracks"), ("artist_id", "artists")),
    "album_artists": (("album_id", "albums"), ("artist_id", "artists")),
    "artist_mbids": (("artist_id", "artists"),),
    "album_genres": (("album_id", "albums"),),
    "album_descriptions": (("album_id", "albums"),),
    "seed_picks": (("album_id", "albums"),),
}
_ITEM_REFS = {
    "segments": (("track_uuid", "tracks"),),
    "audio_features": (("track_uuid", "tracks"),),
    "instruments": (("track_uuid", "tracks"),),
    "track_mbids": (("track_uuid", "tracks"),),
}
# What a row names, itself included: what an entity's own id may take down
_NAME_REFS = {**{t: (("id", t),) for t in (*_ENTITY_TABLES, "genres")}, **_ROW_REFS, **_ITEM_REFS,
              "album_genres": (("album_id", "albums"), ("genre_id", "genres"))}


def existing_entities(conn, ids: dict) -> dict:
    """The subset of `ids` this database already holds, per table."""
    have = {}
    for table, wanted in ids.items():
        if not wanted:
            have[table] = set()
            continue
        rows = sq.db_query(conn, f"SELECT id::text AS id FROM {table} WHERE id = ANY(%s::uuid[])",
                           [sorted(wanted)])
        have[table] = {r["id"] for r in rows}
    return have


def keep_existing(refs: tuple, rows: list, have: dict) -> list:
    """Rows whose every reference names an entity in `have`."""
    return [r for r in rows if all(r.get(col) in have[table] for col, table in refs)]


def drop_misnamed(section: str, rows: list, misnamed: dict) -> list:
    """Rows of a section or a category that name none of the file's misnamed
    entities."""
    refs = [(col, misnamed[table]) for col, table in _NAME_REFS.get(section, ()) if misnamed.get(table)]
    return [r for r in rows if not any(r.get(col) in wrong for col, wrong in refs)]


# This node's own word stands on music with a file here (owned_files): an
# album's and a track's credits and the album's tracklist are its files' and
# this node's canon's, the MBID of an artist of such music the canon's — the
# artist an album here is credited to too, who may perform on none of it.
_ALBUM_HERE = """EXISTS (SELECT 1 FROM album_variants av JOIN owned_files f ON f.album_variant_id = av.id
                          WHERE av.album_id = a.id)"""
_TRACK_HERE = "EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = a.id)"
_ARTIST_HERE = f"""({ARTIST_OWNED} OR EXISTS (
    SELECT 1 FROM album_artists aa JOIN album_variants av ON av.album_id = aa.album_id
             JOIN owned_files f ON f.album_variant_id = av.id
     WHERE aa.artist_id = a.id))"""
_OWN_WORD = {"album_tracks": ("album_id", _ALBUM_HERE), "album_artists": ("album_id", _ALBUM_HERE),
             "track_artists": ("track_id", _TRACK_HERE), "artist_mbids": ("artist_id", _ARTIST_HERE)}


def _places(conn, ids: list, condition: str) -> set:
    """Where in `ids` the ones of `condition` (on a.id) stand."""
    rows = sq.db_query(conn, f"SELECT a.n FROM unnest(%s::uuid[]) WITH ORDINALITY AS a(id, n) WHERE {condition}",
                       [ids])
    return {r["n"] - 1 for r in rows}


def _own_word_stands(conn, section: str, rows: list) -> list:
    """The file's `rows` less those that would add to what this node says of
    its own music (_OWN_WORD). The credit of another album names an artist of
    this music by an MBID only where that MBID is bound to him here."""
    if section not in _OWN_WORD or not rows:
        return rows
    key, condition = _OWN_WORD[section]
    ours = _places(conn, [r.get(key) for r in rows], condition)
    rows = [r for n, r in enumerate(rows) if n not in ours]
    if section != "album_artists" or not rows:
        return rows
    bound = sq.db_query(conn, f"""
        SELECT a.n FROM unnest(%s::uuid[], %s::uuid[]) WITH ORDINALITY AS a(id, mbid, n)
         WHERE a.mbid IS NOT NULL AND {_ARTIST_HERE}
           AND NOT EXISTS (SELECT 1 FROM artist_mbids own WHERE own.mbid = a.mbid AND own.artist_id = a.id)""",
                        [[r.get("artist_id") for r in rows], [r.get("mbid") for r in rows]])
    unsaid = {r["n"] - 1 for r in bound}
    return [{**r, "mbid": None} if n in unsaid else r for n, r in enumerate(rows)]


def plan_import(path: Path, db_dsn: str, *, progress: Optional[ProgressFn] = None) -> dict:
    """Pass one plus what the node thinks of it: the header and summary, how
    much of the file's structure is already here, the carry budget, and
    whether the file needs an explicit yes (more analysed tracks than the
    budget, or Discover new switched off)."""
    import seed_import

    info = verify_export(path, progress=progress)
    ids, misnamed = info.pop("ids"), info.pop("misnamed")
    conn = psycopg2.connect(db_dsn)
    try:
        budget = carry_budget(conn)
        layer_off = seed_import.phantom_layer_off(conn)
        have = existing_entities(conn, {**ids, "genres": misnamed["genres"]})
    finally:
        conn.close()
    # one this node holds is under its own name here, whatever the file calls it
    misnamed = {t: wrong - have[t] for t, wrong in misnamed.items()}
    left_out = {t: len(wrong) for t, wrong in misnamed.items() if wrong}
    if left_out:
        logger.warning("share import: left out for an id that is not its name's: %s",
                       ", ".join(f"{n} {t}" for t, n in left_out.items()))
    analysed = int(info["summary"].get("analysed_tracks") or 0)
    info.update(budget=budget, over_budget=analysed > budget, phantom_layer_off=layer_off,
                needs_confirm=analysed > budget,
                existing={t: len(have[t]) for t in _ENTITY_TABLES},
                named={t: len(ids[t]) for t in _ENTITY_TABLES},
                left_out=left_out, have=have, misnamed=misnamed)
    return info


def apply_import(path: Path, db_dsn: str, *, confirmed: bool = False,
                 existing_only: bool = False, progress: Optional[ProgressFn] = None,
                 cancel: Optional[threading.Event] = None) -> dict:
    """Verify (pass one), then apply (pass two): structural sections through
    seed_import.insert_structural, envelopes through the sync client's
    verify-and-import gate. `existing_only` creates no artist, album or
    track and keeps only what attaches to ones already here (module doc).
    Returns the plan plus per-category counts as the gate reports them."""
    import seed_import
    from desktop.sync_client import SyncClient

    progress = progress or (lambda *_a, **_k: None)
    cancel = cancel or threading.Event()
    plan = plan_import(path, db_dsn, progress=progress)
    if plan["phantom_layer_off"] and not existing_only:
        raise ShareError("Discover new (Beyond your library, discovery.phantom_layer) is off "
                         "— albums you do not own could not be added; switch it on, or "
                         "import into what you already have (--existing-only)")
    if plan["needs_confirm"] and not confirmed:
        raise ShareError(f"{plan['summary']['analysed_tracks']:,} analysed tracks exceed this "
                         f"node's carry budget of {plan['budget']:,} — confirm to import anyway")

    analysed = int(plan["summary"].get("analysed_tracks") or 0)
    imported: dict = {}
    have, misnamed, ai = plan.pop("have"), plan.pop("misnamed"), plan.pop("ai")
    conn = psycopg2.connect(db_dsn)
    client = SyncClient(api_client=None, db_dsn=db_dsn)
    try:
        done = 0
        slotted: set = set()
        landed: set = set()
        held: list = []
        for obj in read_export(path):
            if cancel.is_set():
                raise ShareError("import cancelled")
            if "section" in obj:
                section, rows = obj["section"], obj["rows"]
                if existing_only and section in _ENTITY_TABLES:
                    continue
                if existing_only and section in _ROW_REFS:
                    rows = keep_existing(_ROW_REFS[section], rows, have)
                rows = drop_misnamed(section, rows, misnamed)
                rows = _own_word_stands(conn, section, rows)
                held += seed_import.insert_structural(conn, {section: rows}, fold=False, ai=ai)
                if section == "album_tracks":
                    slotted.update(r["album_id"] for r in rows)
            elif "envelope" in obj:
                # the structural sections end where the envelopes begin: the
                # tracklists land before the long analysis import, which a
                # cancel or a failure may cut short
                if slotted - landed:
                    seed_import.land_tracklists(conn, slotted - landed, held)
                    landed |= slotted
                    held = []
                category, data = obj["envelope"], obj["data"]
                if category == "segments":
                    done += len(data["items"])
                items = drop_misnamed(category, data["items"], misnamed)
                if existing_only:
                    items = keep_existing(_ITEM_REFS[category], items, have)
                data = {**data, "items": items}
                n = client._import_items(category, data) if data["items"] else 0
                imported[category] = imported.get(category, 0) + n
                if category == "segments":
                    progress("importing", tracks_done=done, tracks=analysed)
        # the mint's rule over the tracklists it landed, once their tracks'
        # credits are in (a section is a chunk; insert_structural's own pass
        # saw the slots before the credits): canon.occurrence; and this
        # node's own mints of their groups folded in, once every slot of an
        # album is (a line of 500 rows can end inside one: B-262) — at the
        # first envelope, or here for a file that carries none
        if slotted - landed:
            seed_import.land_tracklists(conn, slotted - landed, held)
    finally:
        client._close_conn()
        conn.close()
    plan["imported"] = imported
    plan["existing_only"] = existing_only
    logger.info("share import applied from %s (existing_only=%s): %s", path.name, existing_only, imported)
    return plan
