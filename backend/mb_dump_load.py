"""Download + load the MusicBrainz fullexport subset into the local ``mb_*`` tables.

The engine behind the canonical-data roadmap: one ~7 GB download replaces tens
of thousands of throttled MB-API calls with unlimited local joins. Loads only
the tables listed in ``TABLES``, never the whole MB schema.

VERIFIED download: the archive's file name carries the dump version, so a
resume only ever continues the same archive, and its SHA-256 is checked
against the mirror's ``SHA256SUMS`` before anything reads it.

ECONOMICAL load path (no intermediate extracted files at all): decompress the
tarball ONCE through ``lbzip2``/``bzip2`` and pipe each needed member's TSV
STRAIGHT into ``COPY mb_x FROM STDIN`` over a normal psycopg2 connection. Peak
disk is just the archive; peak memory is one COPY buffer. Works in-process in
both the Docker backend and the desktop launcher (both reach Postgres over the
network), and as a CLI. Idempotent: ``TRUNCATE`` + reload per table.

FAST load path: indexes + PK/UNIQUE constraints are dropped before each
table's COPY and rebuilt right after (see the index drop/rebuild section). The
drop, TRUNCATE and COPY share one transaction, so ``wal_level=minimal`` skips
WAL for the bulk write and a failed COPY rolls back to the old rows with their
indexes. A DDL snapshot persisted next to the archive makes a crash during the
rebuild recoverable: the next run merges it with the live catalogs and rebuilds.

Column order in the headerless dump TSV == MB ``CreateTables.sql`` order; the
``mb_*`` definitions (001_initial.sql) mirror it, so a default ``COPY`` round-
trips it and a schema drift fails loudly on field count.
"""

import argparse
import logging
import os
import re
import shutil
import subprocess
import tarfile
import time
from contextlib import contextmanager
from typing import Callable, Dict, Optional

from desktop import tls_trust
from deezer_photos import DEEZER_ARTIST_PAGE
from desktop.p2p.mb_slice_queries import BANDCAMP_PAGE, VOICE_LINK_TYPES
from dump_common import (ProgressCb, ProgressReader, collect_index_ddl,
                         NO_HOLD, Hold, download_resumable, drop_indexes, noop as _noop,
                         rebuild_indexes, unlock_all, verify_sha256)

logger = logging.getLogger("mb_dump_load")

_HERE = os.path.dirname(os.path.abspath(__file__))
_DATA = os.environ.get("MB_DUMP_DIR") or os.path.normpath(os.path.join(_HERE, "..", "data", "mbdump"))
VERSION_PATH = os.path.join(_DATA, "VERSION")

# Runtime disk gate (agent quote + update precondition). Measured 2026-08:
# core archive ~7 GB compressed, loaded mb_* tables ~21 GB — in both shipped
# layouts (Docker ./data/*, launcher data_dir/*) they live on ONE volume and
# coexist at stream-load peak. Nominal constants, not a mirror HEAD: the
# budget must answer in milliseconds on the mb_resolve no-dump path.
ARCHIVE_GB = 7.5
TABLES_GB = 21.5
MARGIN_GB = 2.0
# The raw link members parked while the archive streams (stream_load's
# spool): l_artist_recording alone is 1.3 GB of text (2026-12).
SPOOL_GB = 1.5

_MIRROR = "https://data.metabrainz.org/pub/musicbrainz/data/fullexport"

# mb_* table -> dump member basename (under mbdump/ in the tarball).
TABLES = [
    ("mb_area", "area"),
    ("mb_release_group_primary_type", "release_group_primary_type"),
    ("mb_release_group_secondary_type", "release_group_secondary_type"),
    ("mb_artist", "artist"),
    ("mb_artist_alias", "artist_alias"),
    ("mb_artist_credit", "artist_credit"),
    ("mb_artist_credit_name", "artist_credit_name"),
    ("mb_release_group", "release_group"),
    ("mb_release_group_secondary_type_join", "release_group_secondary_type_join"),
    ("mb_release", "release"),
    ("mb_release_country", "release_country"),
    ("mb_release_unknown_country", "release_unknown_country"),
    ("mb_medium_format", "medium_format"),
    ("mb_medium", "medium"),
    ("mb_recording", "recording"),
    # A merged recording's older MBIDs: a file stamped with one reads the
    # recording it was merged into (B-265).
    ("mb_recording_gid_redirect", "recording_gid_redirect"),
    ("mb_track", "track"),
    ("mb_release_label", "release_label"),
    # URL relationships, Bandcamp's and Deezer's artist pages — filtered at
    # COPY time (_ROW_FILTERS, URL_FILTER_REV).
    # The two link members precede url in the core archive, so they are
    # spooled until the surviving url ids are known (stream_load).
    ("mb_url", "url"),
    ("mb_l_artist_url", "l_artist_url"),
    ("mb_l_release_url", "l_release_url"),
    # The voice facts (VOICE-BUILD): vocal credits on recordings and band
    # membership — filtered at COPY time to the rows mb_artist_voice reads
    # (_ROW_FILTERS). The two relation members precede link in the archive,
    # so they are spooled until the surviving link ids are known. The vocal
    # attribute tree is not loaded: 001 ships it (mb_link_attribute_type).
    ("mb_link", "link"),
    ("mb_link_attribute", "link_attribute"),
    ("mb_l_artist_artist", "l_artist_artist"),
    ("mb_l_artist_recording", "l_artist_recording"),
    # Folksonomy tags ship in the smaller mbdump-derived archive, not core
    # mbdump (see _ARCHIVE). The curated genre vocabulary (mb_genre) is NOT in
    # the streamed archives — it lives in the 7 GB core, not worth re-fetching
    # for a ~2k-row static list, so it's populated from the MB API
    # (load_genre_list). Genres are the curated subset of tags — overlap is
    # computed on tag.name ∈ genre.name, never on raw folksonomy tags.
    ("mb_tag", "tag"),
    ("mb_artist_tag", "artist_tag"),
    ("mb_release_group_tag", "release_group_tag"),
]
_MEMBER_TABLE = {f"mbdump/{m}": t for t, m in TABLES}

# The full export is split across archives; each table lives in exactly one.
# Tables not listed default to the 7 GB core "mbdump"; the *_tag/genre tables are
# in the ~480 MB "mbdump-derived", so they (re)load without re-fetching the core.
_DEFAULT_ARCHIVE = "mbdump"
_ARCHIVE = {
    "mb_tag": "mbdump-derived",
    "mb_artist_tag": "mbdump-derived",
    "mb_release_group_tag": "mbdump-derived",
}


def _archive_of(table: str) -> str:
    return _ARCHIVE.get(table, _DEFAULT_ARCHIVE)


def _archive_tables(archive: str) -> list:
    return [(t, m) for t, m in TABLES if _archive_of(t) == archive]


def _archives() -> list:
    """Distinct archives in load order (core first, then derived)."""
    out: list = []
    for t, _ in TABLES:
        a = _archive_of(t)
        if a not in out:
            out.append(a)
    return out


def _dump_path(archive: str, version: str) -> str:
    return os.path.join(_DATA, f"{archive}-{version}.tar.bz2")

# Approx fraction of total load each table represents (by TSV size) — so the bar
# is byte-weighted (smooth) instead of one even 1/10 step per table (which jumps
# unevenly: a 13 MB table and a 750 MB table are NOT each 10% of the work).
# Stable across dump versions (tables grow together); sums to ~1.0.
_LOAD_WEIGHT = {
    "mb_track": 0.32, "mb_recording": 0.25, "mb_release": 0.08,
    "mb_artist": 0.07, "mb_release_group": 0.05, "mb_artist_credit_name": 0.04,
    "mb_artist_credit": 0.03, "mb_medium": 0.03, "mb_release_label": 0.02,
    # The url members are read whole and filtered line by line — the weight
    # is the walk, not the few rows that survive it.
    "mb_url": 0.04, "mb_l_artist_url": 0.02, "mb_l_release_url": 0.02,
    "mb_l_artist_recording": 0.03, "mb_link": 0.01, "mb_link_attribute": 0.0,
    "mb_l_artist_artist": 0.0,
    "mb_artist_alias": 0.02, "mb_area": 0.01,
    "mb_release_country": 0.01, "mb_release_unknown_country": 0.0,
    "mb_release_group_secondary_type_join": 0.0,
    "mb_release_group_primary_type": 0.0, "mb_release_group_secondary_type": 0.0,
    "mb_medium_format": 0.0,
    # derived archive — weights are per-archive (each stream_load sums only its
    # own tables), so these sum to ~1 on their own; the *_tag tables dominate.
    "mb_release_group_tag": 0.65, "mb_artist_tag": 0.30, "mb_tag": 0.05,
}

# progress_cb(update: dict). Phases: checking|downloading|loading|analyzing|done|error
# — the vocabulary and the reader live in dump_common (shared with lb_dump_load).


# ── row filters (COPY text) ─────────────────────────────────────────────────
# A table listed in _ROW_FILTERS keeps only the rows its predicate admits,
# decided line by line on the dump's COPY text (tab-separated; a raw tab or
# newline never occurs inside a field, both are escaped). mb_url keeps
# Bandcamp pages — the one store the Buy affordance targets
# (docs/design/PHANTOM-DISCOVERY.md D5) — and Deezer's artist pages, the
# artist photo's identifier (backend/artist_photo.py, PHOTO-ID-1), which cuts
# MB's ~22M urls to ~1M. The two link tables keep the rows whose url survived, so they need
# the surviving ids first: _FILTER_AFTER names that dependency, and
# stream_load spools such a member to disk when the archive delivers it
# before its dependency (in the core archive l_artist_url and l_release_url
# both precede url). The voice tables (mb_artist_voice) keep the links of
# type 149 (artist–recording "vocal") and 103 ("member of band") — ~196k of
# MB's ~1.2M — the relations and attributes on them, and the vocal attribute
# tree (root 3); l_artist_artist and l_artist_recording precede link.

# daily.bandcamp.com is editorial; every other subdomain is an artist's or a
# label's shop. Bare bandcamp.com is the site itself, never a page to buy from.
# One rule for every mb_url row a node keeps, a slice's included.
_BANDCAMP_URL = re.compile(BANDCAMP_PAGE.encode(), re.IGNORECASE)
_DEEZER_URL = re.compile(DEEZER_ARTIST_PAGE.encode(), re.IGNORECASE)

# The url filter's revision: 1 kept Bandcamp's pages, 2 (PHOTO-ID-1) Deezer's
# artist pages beside them. Each load of mb_url records the revision it was
# filtered under (URL_FILTER_KEY); tables a completed load filtered under an
# older one are stale, listed with the missing ones (stats), and the next
# Update or night's window reads them again from the same version's archive
# — once, the only cost a dump node pays for a wider filter.
URL_FILTER_REV = 2
URL_FILTER_KEY = "musicbrainz.url_filter"
URL_TABLES = ("mb_url", "mb_l_artist_url", "mb_l_release_url")

_VOICE_LINK_TYPES = {str(t).encode() for t in VOICE_LINK_TYPES}

_FILTER_AFTER = {"mb_l_artist_url": "mb_url", "mb_l_release_url": "mb_url",
                 "mb_link_attribute": "mb_link", "mb_l_artist_artist": "mb_link",
                 "mb_l_artist_recording": "mb_link"}


def _row_filters(kept: Dict[str, set]) -> Dict[str, Callable[[list], bool]]:
    """Per-table predicates over the split COPY line. `kept[dep]` is filled
    by the predicate of each _FILTER_AFTER dependency with the ids it admits
    and read by its dependants' — the loader guarantees that order."""
    url_ids, link_ids = kept["mb_url"], kept["mb_link"]

    def keep_url(fields: list) -> bool:
        if _BANDCAMP_URL.match(fields[2]) or _DEEZER_URL.match(fields[2]):
            url_ids.add(int(fields[0]))
            return True
        return False

    def keep_url_rel(fields: list) -> bool:
        return int(fields[3]) in url_ids

    def keep_link(fields: list) -> bool:
        if fields[1] in _VOICE_LINK_TYPES:
            link_ids.add(int(fields[0]))
            return True
        return False

    def keep_on_link(column: int) -> Callable[[list], bool]:
        return lambda fields: int(fields[column]) in link_ids

    return {"mb_url": keep_url,
            "mb_l_artist_url": keep_url_rel, "mb_l_release_url": keep_url_rel,
            "mb_link": keep_link,
            "mb_link_attribute": keep_on_link(0),
            "mb_l_artist_artist": keep_on_link(1), "mb_l_artist_recording": keep_on_link(1)}


class _FilteredReader:
    """A COPY source that hands psycopg2 only the lines `keep` admits. Reads
    the member line by line, so a returned chunk always ends on a row
    boundary; `read` may return fewer than `size` bytes, which COPY accepts
    (only an empty result means end of data)."""

    def __init__(self, fh, keep: Callable[[list], bool]):
        self._fh, self._keep = fh, keep
        self.seen = 0
        self.kept = 0

    def read(self, size: int = -1) -> bytes:
        out: list = []
        got = 0
        while size < 0 or got < size:
            line = self._fh.readline()
            if not line:
                break
            self.seen += 1
            if self._keep(line.rstrip(b"\n").split(b"\t")):
                out.append(line)
                got += len(line)
                self.kept += 1
        return b"".join(out)


def _decompressor() -> Optional[list]:
    """Parallel lbzip2 (≈1 min on a many-core box) if available, else bzip2.
    None → no external tool; fall back to Python's (slower) bz2 stream."""
    for exe in ("lbzip2", "pbzip2", "bzip2"):
        path = shutil.which(exe) or shutil.which(
            os.path.join(os.path.expanduser("~"), "miniconda3", "bin", exe))
        if path:
            return [path, "-dc"]
    return None


# ── version ──────────────────────────────────────────────────────────────────

def latest_version() -> Optional[str]:
    """The newest fullexport version string (e.g. '20260530-001914'), or None
    if the mirror is unreachable. Retried — the mirror intermittently times out
    the TLS handshake, and one blip shouldn't fail the whole update."""
    import httpx
    for attempt in range(3):
        try:
            r = httpx.get(f"{_MIRROR}/LATEST",
                          timeout=httpx.Timeout(30.0, connect=30.0),
                          verify=tls_trust.context())
            r.raise_for_status()
            return r.text.strip() or None
        except Exception as e:
            logger.warning(f"MB latest-version check failed (try {attempt + 1}/3): {e}")
            if attempt < 2:
                time.sleep(2)
    return None


def loaded_version() -> Optional[str]:
    try:
        with open(VERSION_PATH) as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


# ── download (resumable, verified) ───────────────────────────────────────────

_HEX64 = re.compile(r"[0-9a-fA-F]{64}")


def expected_sha256(version: str, archive: str) -> str:
    """The mirror's SHA-256 for ``{archive}.tar.bz2`` at ``version``, from
    that version's SHA256SUMS. Fail closed, like the LB loader: no checksum,
    no download."""
    import httpx
    r = httpx.get(f"{_MIRROR}/{version}/SHA256SUMS", timeout=30.0, follow_redirects=True,
                  verify=tls_trust.context())
    r.raise_for_status()
    name = f"{archive}.tar.bz2"
    for line in r.text.splitlines():
        parts = line.split()
        # "<hex> *<name>": the star is sha256sum's binary-mode marker
        if len(parts) == 2 and parts[1].lstrip("*") == name and _HEX64.fullmatch(parts[0]):
            return parts[0].lower()
    raise RuntimeError(f"no SHA-256 for {name} in {version}/SHA256SUMS")


def _discard_other_versions(archive: str, keep: str) -> None:
    """Delete this archive's files of other versions — an older dump's
    interrupted download, or one saved before the name carried the version —
    so a stale partial neither sits there at gigabytes nor counts as progress
    in disk_budget."""
    other = re.compile(rf"{re.escape(archive)}(-\d{{8}}-\d{{6}})?\.tar\.bz2")
    for name in os.listdir(_DATA) if os.path.isdir(_DATA) else []:
        path = os.path.join(_DATA, name)
        if other.fullmatch(name) and path != keep:
            os.remove(path)
            logger.info("removed %s: not the version being downloaded", name)


def download(version: str, archive: str = _DEFAULT_ARCHIVE,
             progress_cb: ProgressCb = _noop, hold: Hold = NO_HOLD) -> str:
    """Resumable streaming download of ``{archive}.tar.bz2`` for ``version``
    (dump_common.download_resumable: Range resume, stuck-slow reconnect),
    verified against the mirror's SHA-256 before anything reads it. The
    version in the file name is what makes the resume safe: under one fixed
    name an older dump's interrupted download was resumed with a newer
    dump's bytes, and the spliced archive failed mid-load (2026-10-20). A
    mismatch deletes the file: the next attempt starts over instead of
    resuming into a corrupt archive."""
    path = _dump_path(archive, version)
    expected = expected_sha256(version, archive)   # before the 7 GB, not after
    _discard_other_versions(archive, path)
    download_resumable(f"{_MIRROR}/{version}/{archive}.tar.bz2", path,
                       progress_cb, label=f"MB {archive}", hold=hold)
    size = os.path.getsize(path)
    progress_cb({"phase": "verifying", "pct": 0})
    try:
        verify_sha256(path, expected, on_bytes=lambda n: progress_cb(
            {"phase": "verifying", "pct": min(99, round(n / size * 100)) if size else 0}),
            hold=hold)
    except RuntimeError:
        os.remove(path)
        raise
    return path


# ── streaming load ───────────────────────────────────────────────────────────

# Cross-process "reload in flight" signal, a readers-writer lock: stream_load
# (and delete_dump) hold this advisory lock EXCLUSIVE for the whole
# TRUNCATE+COPY; everything that reads or adds to mb_* — canon runs, the
# discography reconcile's probe, slice import and slice serving — takes it
# SHARED and backs off while the loader holds it (half-loaded mb_* tables would
# read as an empty discography and strip phantom shelves). Readers never
# exclude one another: when canon runs held it exclusive, every reconcile
# beside them read "a load is running" and stopped. DB-level so it works no
# matter which process (backend thread, docker exec, launcher) runs the load.
MB_LOAD_LOCK_KEY = 0x6D626C64  # "mbld"


def _ensure_schema(cur, tables) -> None:
    for table, _ in tables:
        cur.execute("SELECT to_regclass(%s)", (table,))
        if cur.fetchone()[0] is None:
            raise RuntimeError(f"table {table} missing — apply mb_* DDL from 001_initial.sql")


# ── index drop/rebuild around COPY (dump_common) ─────────────────────────────
# COPY into indexed tables maintains every index row-by-row — on this dump
# that is ~7 GB of btree+GIN (mb_track alone: 3.2 GB across 4 indexes, and the
# trigram GINs on mb_artist/mb_release_group are the worst per-row cost).
# Dropping indexes + PK/UNIQUE constraints first and rebuilding after the COPY
# replaces incremental maintenance with sorted bottom-up builds (parallel on
# PG18, GIN included) — several times faster end-to-end and yields compact
# indexes. Readers seq-scan meanwhile; the advisory lock already serializes
# every mb_* writer (slice imports block on it, reconcile skips).

# Fraction of a table's progress weight spent in COPY; the rest is the rebuild.
_COPY_FRAC = 0.75


def _saved_ddl_path(archive: str) -> str:
    return os.path.join(_DATA, f"indexes_{archive}.json")


def stream_load(archive: str, version: str,
                progress_cb: ProgressCb = _noop,
                tables: Optional[list] = None, locked: bool = False,
                hold: Hold = NO_HOLD) -> Dict[str, int]:
    """Decompress ``{archive}.tar.bz2`` of ``version`` once and pipe each
    member belonging to that archive straight into ``COPY`` — no extracted
    files, indexes dropped for the COPY and rebuilt per table. ``tables``
    narrows the pass to a subset of the archive's (table, member) pairs — how
    tables added to TABLES after a dump landed are loaded without redoing the
    rest. ``locked``: the caller holds MB_LOAD_LOCK_KEY already (a full load,
    `_load_lock`), so this pass takes it no second time. ``hold`` is asked
    before each table, each index build and each ANALYZE — between
    transactions, under the load lock: the readers back off while it is held
    as they do for the whole load, and releasing it between tables would show
    them a dump half one version and half the next. Returns
    ``{table: load_order}``."""
    from db_pool import get_conn
    path = _dump_path(archive, version)
    if not os.path.exists(path):
        raise RuntimeError(f"dump not found: {path}")

    tables = tables or _archive_tables(archive)
    member_table = {f"mbdump/{m}": t for t, m in tables}
    expected = len(tables)
    in_pass = {t for t, _ in tables}
    kept: Dict[str, set] = {dep: set() for dep in set(_FILTER_AFTER.values())}
    filters = _row_filters(kept)
    # Weights are per pass: a subset load must still walk the bar to 100.
    total_w = sum(_LOAD_WEIGHT.get(t, 0.01) for t, _ in tables) or 1.0

    decomp = _decompressor()
    proc = None
    if decomp:
        proc = subprocess.Popen(decomp + [path], stdout=subprocess.PIPE)
        tar = tarfile.open(fileobj=proc.stdout, mode="r|")
    else:
        tar = tarfile.open(path, mode="r:bz2")  # Python bz2, single-thread

    counts: Dict[str, int] = {}
    spooled: list = []   # (table, path, size) parked until their dependency lands
    t0 = time.monotonic()
    try:
        with get_conn() as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                _ensure_schema(cur, tables)
                # Session-level lock on a POOLED connection — must be
                # released explicitly (finally below), not on conn close.
                if not locked:
                    cur.execute("SELECT pg_advisory_lock(%s)", (MB_LOAD_LOCK_KEY,))
            try:
                ddl = collect_index_ddl(conn, [t for t, _ in tables], _saved_ddl_path(archive))
                cum_w = 0.0  # byte-weighted progress accumulated over completed tables

                def _load_table(table: str, fh, size: int) -> None:
                    nonlocal cum_w
                    hold()
                    w = _LOAD_WEIGHT.get(table, 0.01) / total_w
                    # overall pct = (completed weight + this table's weight × byte frac)
                    def _on_bytes(read_bytes, _w=w, _c=cum_w, _s=size, _t=table):
                        frac = (read_bytes / _s) if _s else 0.0
                        progress_cb({"phase": "loading", "table": _t,
                                     "pct": min(99, round((_c + _w * _COPY_FRAC * frac) * 100))})
                    reader = ProgressReader(fh, _on_bytes)
                    keep = filters.get(table)
                    if keep:
                        reader = _FilteredReader(reader, keep)
                    with conn.cursor() as cur:
                        # One transaction for the drop, TRUNCATE and COPY:
                        # under wal_level=minimal the COPY then skips WAL
                        # entirely, readers never see a half-loaded table, and
                        # a failed COPY rolls back to the old rows WITH their
                        # indexes. Dropped outside it, a failed COPY left the
                        # live table unindexed until a later load got past it.
                        cur.execute("BEGIN")
                        drop_indexes(cur, table, ddl[table])
                        cur.execute(f"TRUNCATE {table}")
                        cur.copy_expert(f"COPY {table} FROM STDIN", reader)
                        cur.execute("COMMIT")
                    if keep:
                        logger.info("%s: kept %d of %d rows", table,
                                    reader.kept, reader.seen)
                    def _on_frac(frac, _w=w, _c=cum_w, _t=table):
                        part = _COPY_FRAC + (1 - _COPY_FRAC) * min(frac, 1.0)
                        progress_cb({"phase": "indexing", "table": _t,
                                     "pct": min(99, round((_c + _w * part) * 100))})
                    rebuild_indexes(conn, ddl[table], _on_frac, hold)
                    cum_w += w
                    counts[table] = len(counts) + 1
                    progress_cb({"phase": "loading", "table": table,
                                 "pct": min(99, round(cum_w * 100))})
                    logger.info("loaded %s (%d/%d)", table, len(counts), expected)

                for member in tar:
                    table = member_table.get(member.name)
                    if not table:
                        continue
                    fh = tar.extractfile(member)
                    if fh is None:
                        continue
                    dep = _FILTER_AFTER.get(table)
                    if dep and dep in in_pass and dep not in counts:
                        # Its filter needs ids the archive has not delivered
                        # yet — park the raw member on disk, load it after.
                        hold()
                        spath = os.path.join(_DATA, f"spool_{table}.tsv")
                        progress_cb({"phase": "loading", "table": table,
                                     "pct": min(99, round(cum_w * 100))})
                        spooled.append((table, spath, member.size or 0))
                        with open(spath, "wb") as out:
                            shutil.copyfileobj(fh, out, 1 << 20)
                        logger.info("spooled %s (%d MB) until %s is loaded",
                                    table, (member.size or 0) >> 20, dep)
                    else:
                        if dep and dep not in in_pass and not kept[dep]:
                            # The dependency was loaded in an earlier pass —
                            # its surviving ids come from the table itself.
                            with conn.cursor() as cur:
                                cur.execute(f"SELECT id FROM {dep}")
                                kept[dep].update(r[0] for r in cur.fetchall())
                        _load_table(table, fh, member.size or 0)
                    if len(counts) + len(spooled) == expected:
                        break  # everything in this archive is in — skip the tail
                for table, spath, size in spooled:
                    with open(spath, "rb") as fh:
                        _load_table(table, fh, size)
            finally:
                unlock_all(conn)
    finally:
        try:
            tar.close()
        except Exception:
            pass
        if proc:
            if proc.stdout:
                proc.stdout.close()
            proc.terminate()
            proc.wait()
        # A spool serves only the pass that wrote it: a failed pass must not
        # leave a gigabyte of raw member text behind.
        for _, spath, _ in spooled:
            try:
                os.remove(spath)
            except FileNotFoundError:
                pass

    if len(counts) != expected:
        raise RuntimeError(f"loaded only {len(counts)}/{expected} tables from {archive}")

    progress_cb({"phase": "analyzing"})
    with get_conn() as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            # Per table (not one statement) so multi-minute ANALYZE over 21 GB
            # moves the bar instead of freezing at the loading pct.
            for i, (t, _) in enumerate(tables):
                hold()
                progress_cb({"phase": "analyzing", "table": t,
                             "pct": round(i / len(tables) * 100)})
                cur.execute(f"ANALYZE {t}")
            if in_pass.issuperset(URL_TABLES):
                cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb) "
                            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                            (URL_FILTER_KEY, str(URL_FILTER_REV)))
    # Every table is loaded and re-indexed — the crash-file has served its
    # purpose (a future load re-snapshots the live catalogs).
    try:
        os.remove(_saved_ddl_path(archive))
    except FileNotFoundError:
        pass
    logger.info("stream_load %s done in %.0fs", archive, time.monotonic() - t0)
    return counts


# ── orchestrator ─────────────────────────────────────────────────────────────

@contextmanager
def _load_lock():
    """MB_LOAD_LOCK_KEY held exclusive from the first COPY of a full load
    until its completion marker is written — `hold()` takes it, the block's
    end releases it. A rebuild of the slice catalogue that waited on the lock
    then finds the marker and leaves the dump alone (desktop/p2p/
    slice_rebuild.rebuild), instead of truncating it between the COPY and
    the marker."""
    from db_pool import get_conn
    with get_conn() as conn:
        conn.autocommit = True
        held = []

        def hold() -> None:
            if not held:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_lock(%s)", (MB_LOAD_LOCK_KEY,))
                held.append(True)
        try:
            yield hold
        finally:
            unlock_all(conn)


# The owned artists a file of which is stamped with an MBID MusicBrainz merged
# into another recording: their canon is due again once the redirects land.
REDIRECTED_WAKE_SQL = """
    UPDATE artists ar SET last_mb_sync = NULL
     WHERE ar.last_mb_sync IS NOT NULL AND EXISTS (
           SELECT 1 FROM track_artists ta
             JOIN owned_files f ON f.track_id = ta.track_id
             JOIN mb_recording_gid_redirect g ON g.gid = f.recording_mbid
            WHERE ta.artist_id = ar.id AND ta.role = 'primary')
"""


def download_and_load(progress_cb: ProgressCb = _noop, force: bool = False,
                      hold: Hold = NO_HOLD) -> Dict:
    """Full update: pick newest version, download if needed, stream-load, stamp
    the VERSION marker; ``hold`` is where it gives way to the music. Returns
    ``{version, loaded, skipped_download}``."""
    progress_cb({"phase": "checking"})
    version = latest_version()
    if not version:
        raise RuntimeError("could not reach the MusicBrainz mirror")

    # "Up to date" keys on the VERSION marker + DB contents, NOT the archive —
    # which is deleted after each successful load — so a re-"Update" on the
    # current version does nothing instead of re-downloading 7 GB.
    if not force and loaded_version() == version and stats().get("loaded"):
        missing = missing_tables()
        if not missing:
            progress_cb({"phase": "done", "version": version})
            return {"version": version, "loaded": True, "up_to_date": True}
        # Tables added to TABLES since this dump landed: fetch the same
        # version's archives again and load just those — the rest of the
        # dump is untouched, so none of the post-load refreshes below apply.
        # (A dump older than the mirror's newest takes the full path, which
        # loads everything, the new tables included.)
        logger.info("MB dump %s is current but lacks %s — loading those",
                    version, missing)
        for archive in _archives():
            subset = [(t, m) for t, m in _archive_tables(archive) if t in missing]
            if not subset:
                continue
            path = download(version, archive, progress_cb, hold)
            stream_load(archive, version, progress_cb, tables=subset, hold=hold)
            try:
                os.remove(path)
            except OSError:
                pass
        from db_pool import db_execute
        if "mb_recording_gid_redirect" in missing:
            # the one added table the canon reads: the owned artists whose
            # files are stamped with a merged recording's MBID read them again
            db_execute(REDIRECTED_WAKE_SQL)
        if "mb_l_artist_recording" in missing:
            # the voice tables (VOICE-BUILD): every group takes its singers'
            # voice now, once, and its bio's word goes (mb_artist_voice)
            hold()
            logger.info("MB dump %s: type or gender of %d artist(s) set from the voice tables",
                        version, _apply_mb_artist_facts())
        if set(URL_TABLES) & set(missing):
            # an MBID that now names its Deezer page: the photo its evidence
            # picked is picked again by the page, at its next request
            import artist_photo
            artist_photo.recheck()
        # The node holds every wire table again → it is a dump source again:
        # the peer surfaces serve it and the DHT announces it from this event
        db_execute("NOTIFY sautium_mb_sources")
        db_execute("NOTIFY sautium_mb_dump")
        progress_cb({"phase": "done", "version": version})
        return {"version": version, "loaded": True, "up_to_date": False,
                "added": missing}

    with _load_lock() as take_lock:
        _full_load(version, progress_cb, take_lock, hold)
    # What the node learned while it asked MusicBrainz no longer binds a node
    # that holds its database: a pairing its answers refuted is the dump's to
    # judge now, and a cooldown on asking it would only keep the "waits for
    # MusicBrainz" notice up on a node that never asks.
    import api_cooldown
    import musicbrainz
    from desktop.p2p import mb_asks
    from db_pool import db_execute
    db_execute("DELETE FROM mb_refuted_bindings")
    api_cooldown.clear(musicbrainz.COOLDOWN_SOURCE)
    # The answers' consumer finds it no longer asks: it empties its queue and
    # wakes what waited, now rather than at its next wake.
    db_execute(f"NOTIFY {mb_asks.CHANNEL}")
    # The marker ends the "looking for a catalog node" notice
    # (routers/settings._notices_state): wake the channel that shows it.
    db_execute("NOTIFY sautium_notices")
    # Wake the mb-capability listener: the Discovery chip flips to the
    # enabled 'local' state the moment the full load lands.
    db_execute("NOTIFY sautium_mb_sources")
    # The dump job's end is what serves it: the peer surfaces read the
    # marker again and the DHT announces the capability — no restart
    # (p2p_manager._dumps_changed, main._dumps_changed)
    db_execute("NOTIFY sautium_mb_dump")
    # Last, once the dump's own steps are done: a composer written "Last,
    # First" takes the name the dump's sort name says it stands for, and a
    # comma value the dump knows whole is one name, not a list
    # (credits._names_of), so a dump that arrives after the scan names its
    # credits now (CREDITS-1-DESIGN §5.3, §12.6).
    _rename_composers("under the dump's names")
    # The dump's Deezer pages as it holds them now: a photo picked by evidence
    # for an MBID that names one is picked again by it, at its next request
    import artist_photo
    artist_photo.recheck()
    progress_cb({"phase": "done", "version": version})
    return {"version": version, "loaded": True, "up_to_date": False}


def _apply_mb_artist_facts() -> int:
    """Every bound artist's type and gender derived again under the mb_artist
    rows held (apply_mb_artist_facts); the rows changed."""
    from db_pool import db_execute
    return db_execute("SELECT apply_mb_artist_facts(ARRAY(SELECT DISTINCT artist_id "
                      "FROM artist_mbids)) AS n")["n"]


def _rename_composers(why: str) -> None:
    from credits import rederive_commas
    from database import get_db_context
    with get_db_context() as db:
        renamed = rederive_commas(db)
        db.commit()
    if renamed:
        logger.info("composer credits derived again for %d track(s) %s", renamed, why)


def _full_load(version: str, progress_cb: ProgressCb, take_lock: Callable[[], None],
               hold: Hold = NO_HOLD) -> None:
    """Every archive of `version` loaded, the post-load refreshes, and the
    completion marker — under the load lock from the first COPY on. Every
    archive is downloaded and verified before the lock is taken: a wait for
    the music there keeps nothing from the readers."""
    paths = [download(version, archive, progress_cb, hold)   # resumes this version's partial
             for archive in _archives()]
    for archive, path in zip(_archives(), paths):
        take_lock()
        stream_load(archive, version, progress_cb, locked=True, hold=hold)
        # Reclaim the archive — the data now lives in the DB, and a future
        # update re-downloads the (newer) version anyway.
        try:
            os.remove(path)
        except OSError:
            pass
    # Album genres (source='mb') derive from release_group_tag ∩ genre — rebuild
    # so a dump reload keeps them in sync, under the vocabulary held (asked
    # again below). Non-fatal.
    hold()
    try:
        from canon.genres import refresh_album_mb_genres
        refresh_album_mb_genres(progress_cb)
    except Exception as e:
        logger.warning("album mb-genre refresh failed (kept previous): %s", e)
    # The type and gender MusicBrainz states for every bound artist, under
    # the rows just loaded (apply_mb_artist_facts, LASTFM-LAZY-1). Like the
    # genres above it derives from a load that is whole already: a failure
    # keeps the values held, said, and the load stays done.
    hold()
    from db_pool import db_execute
    try:
        changed = _apply_mb_artist_facts()
        logger.info("MB dump %s: type or gender of %d artist(s) set from it", version, changed)
    except Exception as e:
        logger.error("MB dump %s: artist type and gender not set from it (kept previous): %s",
                     version, e)
    # Fresh MB data invalidates missing-album discovery: un-stamp so the
    # background reconcile re-derives every canonized artist's phantom
    # shelf against the new dump (incl. release years once
    # mb_release_country is populated).
    db_execute("UPDATE artists SET last_album_sync = NULL")
    # Blobs cut from an earlier dump, and every blob this node did not build
    # (no match key: one it took as a replica before the load): a dump node
    # serves its own builds from this one (mb_slice_queries.serve_slices), and
    # one signed by a key it shares — a sibling node of the same account —
    # would pass for its own, its presence telling a timed asker what this node
    # once fetched.
    db_execute("DELETE FROM mb_slice_blobs WHERE dump_version <> %s OR match_key IS NULL", (version,))
    with open(VERSION_PATH, "w") as f:
        f.write(version)
    # Completion marker IN THE DB — the per-DSN truth that a FULL load
    # finished here. The VERSION file alone can't carry that: it is shared
    # between runtimes on a dev host, and slice imports populate mb_artist
    # on dump-less nodes (see mb_slice_queries.DB_VERSION_KEY).
    # In its transaction, every owned artist is due again: what the canon
    # decided on a minute's slices, or on an older dump, is decided again on
    # this one (the post-load pass and every pass after it take them by their
    # watermark; MASTER-PI F26)
    import json as _json
    from canon.content import WAKE_OWNED_SQL
    from db_pool import transaction
    with transaction() as cur:
        cur.execute(
            "INSERT INTO user_settings (key, value) VALUES "
            "('musicbrainz.db_version', %s::jsonb) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (_json.dumps(version),))
        cur.execute(WAKE_OWNED_SQL)
        woken = cur.rowcount
    logger.info("MB dump %s marked loaded; %d owned artist(s) due for the canon again", version, woken)
    # Genres aren't in the dump archives: the curated vocabulary is asked of the
    # web service, queued for the one consumer of MusicBrainz's pace — asked
    # again after a pause or a failure until it is stored, and the albums'
    # genres derived again under it then, the marker being written
    # (mb_answers.ask_genre_list). Until 2026-12-01 asked once, before the
    # derive above: a pause left the node without it until the next load.
    import mb_answers
    mb_answers.ask_genre_list()


def load_genre_list(progress_cb: ProgressCb = _noop) -> int:
    """Populate mb_genre from MusicBrainz's curated genre vocabulary
    (ws/2/genre/all). Genres aren't in the streamed dump archives (they live in
    the 7 GB core, not worth re-fetching for a ~2k-row static list). Names only —
    that's all the genre filter needs (tag.name ∈ genre.name). Idempotent."""
    import musicbrainz
    from psycopg2.extras import execute_values
    from db_pool import get_conn
    # Through the one client: its pace, its User-Agent and its failure kinds,
    # beside every other question this node asks MusicBrainz.
    names = musicbrainz.genre_names()
    with get_conn() as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("TRUNCATE mb_genre")
            execute_values(cur, "INSERT INTO mb_genre (name) VALUES %s",
                           [(n,) for n in names])
            cur.execute("ANALYZE mb_genre")
    logger.info("loaded %d genres from MB", len(names))
    progress_cb({"phase": "genres", "count": len(names)})
    return len(names)



# ── stats (cheap, for the UI) ────────────────────────────────────────────────

def stats() -> Dict:
    """reltuples estimates + on-disk size + loaded version. No count(*) scans.
    ``loaded`` needs the full load's in-DB marker too, as the ListenBrainz
    loader's does: a slice node's mb_artist has rows (the slices it asked
    for) and no dump."""
    from db_pool import db_query, db_query_one
    rows = db_query("""
        SELECT c.relname,
               GREATEST(c.reltuples, 0)::bigint AS est_rows,
               pg_total_relation_size(c.oid) AS bytes
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = ANY(%(t)s)
    """, {"t": [t for t, _ in TABLES]})
    by = {r["relname"]: r for r in rows}
    loaded = sum(int(by.get(t, {}).get("est_rows", 0)) for t, _ in TABLES)
    size = sum(int(by.get(t, {}).get("bytes", 0)) for t, _ in TABLES)
    # Tables with no rows behind a COMPLETED load here — the ones added to
    # TABLES after this dump landed (the url tables, 2026-09-17). Keyed on the
    # in-DB marker, not the VERSION file: on a dev host the file is shared
    # with a launcher whose own PG holds no dump, and every table would read
    # as missing there. The loader ANALYZEs after COPY, so reltuples is exact.
    full_load_here = db_query_one(
        "SELECT 1 AS x FROM user_settings WHERE key = 'musicbrainz.db_version'") is not None
    # ...and the url tables a load filtered under an older URL_FILTER_REV:
    # their rows are stale, read again as the missing ones are
    url_rev = db_query_one("SELECT value::int AS rev FROM user_settings WHERE key = %(k)s",
                           {"k": URL_FILTER_KEY})
    stale = URL_TABLES if (url_rev["rev"] if url_rev else 1) < URL_FILTER_REV else ()
    missing = ([t for t, _ in TABLES if int(by.get(t, {}).get("est_rows", 0)) <= 0 or t in stale]
               if full_load_here else [])
    return {
        "loaded": full_load_here and int(by.get("mb_artist", {}).get("est_rows", 0)) > 0,
        "version": loaded_version(),
        "total_records": loaded,
        "size_bytes": size,
        "tables": len(by),
        "missing_tables": missing,
        # What the catalogue actually holds, for the UI to name. Same free
        # reltuples read as the totals above — the loader ANALYZEs each table
        # after the bulk COPY and nothing writes to them afterwards, so these
        # match count(*) exactly (verified: 4,386,143 / 2,921,591).
        "catalogue": {
            "albums":     int(by.get("mb_release_group", {}).get("est_rows", 0)),
            "artists":    int(by.get("mb_artist", {}).get("est_rows", 0)),
            "recordings": int(by.get("mb_recording", {}).get("est_rows", 0)),
        },
    }


def missing_tables() -> list:
    """The TABLES this node's completed dump lacks — see stats()."""
    return list(stats().get("missing_tables") or [])


def disk_budget() -> Dict:
    """Can this volume take the dump? Free space is measured at the archive
    dir, which shares the volume with the Postgres datadir in every shipped
    layout — the two big consumers.

    Fresh install peak = archive + loaded tables coexisting through
    stream-load. With a dump already loaded the tables TRUNCATE-then-COPY
    into space they already occupy, so only the (re)download must fit; bytes
    already on disk count toward the download (resume)."""
    try:
        free_gb = shutil.disk_usage(_DATA if os.path.isdir(_DATA)
                                    else os.path.dirname(_DATA)).free / 1e9
    except OSError:
        free_gb = 0.0
    have_archive = 0.0
    if os.path.isdir(_DATA):
        for name in os.listdir(_DATA):
            if name.endswith(".tar.bz2"):
                try:
                    have_archive += os.path.getsize(os.path.join(_DATA, name)) / 1e9
                except OSError:
                    pass
    download_gb = max(0.0, ARCHIVE_GB - have_archive)
    if download_gb < 0.3:
        # ARCHIVE_GB is nominal; a fully-downloaded archive (~7.4 real vs
        # 7.5 nominal) must read as "nothing left", not "0.1 GB left".
        download_gb = 0.0
    tables_gb = 0.0 if stats().get("loaded") else TABLES_GB
    required_gb = download_gb + tables_gb + SPOOL_GB + MARGIN_GB
    return {
        "download_gb": round(download_gb, 1),
        "required_gb": round(required_gb, 1),
        "free_gb": round(free_gb, 1),
        "can_fit": free_gb >= required_gb,
    }


def delete_dump() -> Dict:
    """Remove the local dump: TRUNCATE the mb_* tables, drop the VERSION
    marker and the downloaded archives. The reverse of the wizard's opt-in —
    what makes a pre-ticked default fair.

    Sliced facts imported from peers live in the same tables and go with
    them; mb_slice_fetches is cleared too, so those names re-open for
    fetching instead of staying closed against data that is gone. Held
    under the loader's advisory lock — never mid-load."""
    import shutil

    from db_pool import db_execute, get_conn
    freed = stats().get("size_bytes", 0)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (MB_LOAD_LOCK_KEY,))
            if not cur.fetchone()[0]:
                raise RuntimeError("a dump load is running")
            try:
                cur.execute("TRUNCATE " + ", ".join(t for t, _ in TABLES))
                cur.execute("DELETE FROM mb_slice_fetches")
                cur.execute("DELETE FROM mb_slice_blobs")
                cur.execute("DELETE FROM user_settings "
                            "WHERE key = 'musicbrainz.db_version'")
            finally:
                cur.execute("SELECT pg_advisory_unlock(%s)", (MB_LOAD_LOCK_KEY,))
    for path in (VERSION_PATH,):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    for name in os.listdir(_DATA) if os.path.isdir(_DATA) else []:
        if name.endswith(".tar.bz2"):
            try:
                os.remove(os.path.join(_DATA, name))
            except OSError:
                pass
    # the composers the dump had named take their written names again, and
    # a list it knew whole its writers: the rule is the same for every node
    # without it (credits._names_of)
    _rename_composers("as their tags write them, the dump gone")
    # what MusicBrainz stated of an artist goes with its rows: his type and
    # gender fall back to the bio's word (LASTFM-LAZY-1)
    logger.info("MB dump removed: type or gender of %d artist(s) taken back",
                _apply_mb_artist_facts())
    db_execute("NOTIFY sautium_mb_dump")
    logger.info("MB dump deleted (~%.1f GB of tables freed)", freed / 1e9)
    return {"deleted": True, "freed_bytes": freed}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Download + load the MusicBrainz dump subset")
    ap.add_argument("--force", action="store_true", help="re-download even if current")
    ap.add_argument("--load-only", metavar="VERSION",
                    help="stream-load the archives already on disk for VERSION")
    args = ap.parse_args()
    cb = lambda u: logger.info("progress %s", u)
    if args.load_only:
        for a in _archives():
            stream_load(a, args.load_only, cb)
    else:
        print(download_and_load(cb, force=args.force))


if __name__ == "__main__":
    main()
