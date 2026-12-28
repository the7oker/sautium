"""Download + load the MusicBrainz fullexport subset into the local ``mb_*`` tables.

The engine behind the canonical-data roadmap: one ~8 GB download replaces tens
of thousands of throttled MB-API calls with unlimited local joins. Loads only
the tables listed in ``TABLES``, never the whole MB schema.

VERIFIED download: from the project's mirror (worker/mirror.js), one version a
week, with MetaBrainz's own server behind it. The mirror is trusted to be
there, never for what it gives: the archive's SHA-256 is checked against the
version's ``SHA256SUMS`` before anything reads it, and the mirror's copy of
those against MetaBrainz's signature (metabrainz_key). The archive's file name
carries the dump version, so a resume only ever continues the same archive,
whoever gave its first part.

ECONOMICAL load path (no intermediate extracted files at all): decompress the
tarball ONCE through ``lbzip2``/``bzip2`` and pipe each needed member's TSV
STRAIGHT into ``COPY mb_x FROM STDIN`` over a normal psycopg2 connection. Peak
disk is just the archive; peak memory is one COPY buffer. Works in-process in
both the Docker backend and the desktop launcher (both reach Postgres over the
network), and as a CLI. Idempotent: every table is made anew.

FAST load path: each table is copied into a new one without indexes or
PK/UNIQUE constraints, given its keys there, and takes the old one's place;
the plain indexes are built right after (see the index section). The new table
and its COPY share one transaction, so ``wal_level=minimal`` skips WAL for the
bulk write and the rows are written FROZEN, as a VACUUM would leave them: the
first to read them, an index build, else marks each page, and under page
checksums a marked page goes into the log whole — the tables' own size once
more beside them. A failed COPY leaves the old rows with their indexes, and
whoever reads the table meanwhile reads the old one whole — but for what a cut
first load had brought (stream_load's ``anew``). The change of place
waits for a backup under way (dump_common.change_place). A load the end of
its process cuts — the machine switched off — is finished at the next start
where its archives are on the disk (dump_job.finish_cut): its working tables go and the indexes it had not built
are built from the DDL snapshot persisted next to the archive (mend), before
any wait, and the whole load runs again from the archives, which stay on the
disk until it is done (LOADING_KEY), or one is no good (dump_common.refusing).
A person's Cancel cuts it the same way (dump_common.Cancelled) and has it
mended at once; it is finished when they ask for it.

Column order in the headerless dump TSV == MB ``CreateTables.sql`` order; the
``mb_*`` definitions (001_initial.sql) mirror it, so a default ``COPY`` round-
trips it and a schema drift fails loudly on field count — before the first
table changes place, where the archive names a schema we do not know (_look).
"""

import argparse
import glob
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from desktop import db_init, dump_sizes, tls_trust
from desktop.config_manager import write_whole
from desktop.p2p.mb_slice_queries import BANDCAMP_PAGE, LOADING_KEY, VOICE_LINK_TYPES
import dump_common
import metabrainz_key
from dump_common import (absent, BadArchive, ProgressCb, ProgressReader, answered, change_place, collect_index_ddl, copy_rows,
                         discard_other_versions, NO_HOLD, Hold, download_resumable, empty_tables, ending, is_key,
                         known_columns, live_index_ddl, load_lock, noop as _noop, reading, rebuild_indexes,
                         record_load, refusing, saved_index_ddl, silent, standing, table_stats, unlock_all, verified)

logger = logging.getLogger("mb_dump_load")

_HERE = os.path.dirname(os.path.abspath(__file__))
_DATA = os.environ.get("MB_DUMP_DIR") or os.path.normpath(os.path.join(_HERE, "..", "data", "mbdump"))
VERSION_PATH = os.path.join(_DATA, "VERSION")

# Runtime disk gate (agent quote + update precondition): the archives and the
# tables coexist at stream-load peak, on one disk or on two (disk_budget).
# Measured sizes, not a mirror HEAD: the budget must answer in milliseconds on
# the mb_resolve no-dump path.
SIZES = dump_sizes.MUSICBRAINZ

# Who has the dumps: the project's mirror (worker/mirror.js) and MetaBrainz's
# own server, slow and everybody's, asked where the mirror gives nothing. Both
# lay them out alike: LATEST, and a folder of each version
_MIRROR = "https://sautium-mirror.sautium.workers.dev/musicbrainz"
_METABRAINZ = "https://data.metabrainz.org/pub/musicbrainz/data/fullexport"
# The mirror takes a version a week. One older than this is a copy nobody keeps
MIRROR_DAYS = 21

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
    # URL relationships, Bandcamp's pages — filtered at COPY time
    # (_row_filters).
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
    # the streamed archives — it lives in the 8 GB core, not worth re-fetching
    # for a ~2k-row static list, so it's populated from the MB API
    # (load_genre_list). Genres are the curated subset of tags — overlap is
    # computed on tag.name ∈ genre.name, never on raw folksonomy tags.
    ("mb_tag", "tag"),
    ("mb_artist_tag", "artist_tag"),
    ("mb_release_group_tag", "release_group_tag"),
]
_MEMBER_TABLE = {f"mbdump/{m}": t for t, m in TABLES}

# The full export is split across archives; each table lives in exactly one.
# Tables not listed default to the 8 GB core "mbdump"; the *_tag/genre tables are
# in the ~540 MB "mbdump-derived", so they (re)load without re-fetching the core.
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
# (docs/design/PHANTOM-DISCOVERY.md D5) — which cuts MB's ~22M urls to under
# 1M. The two link tables keep the rows whose url survived, so they need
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
        if _BANDCAMP_URL.match(fields[2]):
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

_VERSION = re.compile(r"\d{8}-\d{6}")


class NotOffered(RuntimeError):
    """Nobody asked has a version, or not as MetaBrainz signed it: it left
    MetaBrainz's server, which keeps a week of them, and the mirror."""

    def __init__(self, version: str):
        super().__init__(f"MusicBrainz's {version} is not offered any more")
        self.version = version


@contextmanager
def _offered(version: str):
    """NotOffered, where a file of `version` is asked for and nobody has it."""
    import httpx
    try:
        yield
    except httpx.HTTPStatusError as e:
        if not absent(e):
            raise
        raise NotOffered(version) from e


def _small(url: str) -> bytes:
    """A file of a few lines. Retried — the handshake intermittently times
    out, and one blip shouldn't fail the whole update. The mirror is given ten
    seconds: behind it there is MetaBrainz's server, and some networks swallow
    its address without a word. It is asked again for LATEST alone: that blip
    would send eight gigabytes to the slow server, one of the sums' a few lines."""
    import httpx
    tries, seconds = (3, 30.0) if not url.startswith(_MIRROR) else (2 if url.endswith("/LATEST") else 1, 10.0)
    for tries_left in reversed(range(tries)):
        try:
            r = httpx.get(url, timeout=httpx.Timeout(seconds), follow_redirects=True,
                          verify=tls_trust.context())
            r.raise_for_status()
            return r.content
        except httpx.HTTPError as e:
            if not silent(e) or not tries_left:
                raise
            logger.warning("%s does not answer (%d more tries): %s", url, tries_left, e)
            time.sleep(2)


def _newest_at(source: str) -> str:
    """The version `source` names as its newest, e.g. '20260530-001914'."""
    version = _small(f"{source}/LATEST").decode("utf-8", "replace").strip()
    if not _VERSION.fullmatch(version):
        raise RuntimeError("the MusicBrainz mirror names no version")
    return version


def _mirrors_version() -> Optional[str]:
    """The version the mirror offers, or None where it is as good as not
    there: whatever is wrong with it, MetaBrainz's server is behind it."""
    import httpx
    try:
        version = _newest_at(_MIRROR)
        if datetime.now(timezone.utc) - metabrainz_key.version_time(version) > timedelta(days=MIRROR_DAYS):
            logger.warning("the mirror's version, %s, is over %d days old", version, MIRROR_DAYS)
            return None
        return version
    except (httpx.HTTPError, RuntimeError, ValueError) as e:
        logger.warning("the mirror names no version: %s", e)
        return None


def latest_version(but: Optional[str] = None) -> Optional[str]:
    """The version a load takes now, or None if nobody answers (`silent`):
    the mirror's, or MetaBrainz's newest where the mirror offers none, or only
    `but`, which was not to be had. Older than the one held where the node took
    that from MetaBrainz's server: whoever asks compares. But a dump that lacks
    tables added to TABLES since wants its own version's archives, or a newer
    dump whole: an older one never takes its place."""
    import httpx
    version = _mirrors_version()
    held = loaded_version() or ""
    if version and version != but and not (held > version and missing_tables()):
        return version
    try:
        return _newest_at(_METABRAINZ)
    except httpx.HTTPError as e:
        if not silent(e):
            raise
        return None


def loaded_version() -> Optional[str]:
    try:
        with open(VERSION_PATH) as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


# ── download (resumable, verified) ───────────────────────────────────────────

_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
# The tries in a row that bring nothing before a version MetaBrainz's server
# has no more is given up with the mirror silent: six minutes of it. What was
# fetched goes with the version, and the next one comes at that server's pace
_TRIES = 8


def _listed(sums: bytes, name: str) -> Optional[str]:
    for line in sums.decode("utf-8", "replace").splitlines():
        parts = line.split()
        # "<hex> *<name>": the star is sha256sum's binary-mode marker
        if len(parts) == 2 and parts[1].lstrip("*") == name and _HEX64.fullmatch(parts[0]):
            return parts[0].lower()
    return None


def expected_sha256(version: str, archive: str) -> str:
    """The SHA-256 of ``{archive}.tar.bz2`` at ``version``, by that version's
    SHA256SUMS: the mirror's where MetaBrainz's signature of them holds and
    they list it (MetaBrainz signs its MD5SUMS too), else those MetaBrainz's
    own server gives, its certificate vouching for them. So a mirror that lies
    is passed over, and the day MetaBrainz signs with another key than the
    pinned one costs the mirror alone, not every load. Fail closed, like the
    LB loader: no checksum, no download."""
    import httpx
    name, folder = f"{archive}.tar.bz2", f"{_MIRROR}/{version}"
    try:
        sums = _small(f"{folder}/SHA256SUMS")
        metabrainz_key.verify(sums, _small(f"{folder}/SHA256SUMS.asc"), version)
        if found := _listed(sums, name):
            return found
        why = f"{name} is not among them"
    except (httpx.HTTPError, metabrainz_key.NotSigned) as e:
        why = str(e)
    logger.warning("MB %s: the mirror's checksums are not taken (%s), MetaBrainz's server is asked", version, why)
    with _offered(version):
        found = _listed(_small(f"{_METABRAINZ}/{version}/SHA256SUMS"), name)
    if not found:
        raise RuntimeError(f"no SHA-256 for {name} in {version}/SHA256SUMS")
    return found


def _any_version(archive: str) -> "re.Pattern":
    """The names of this archive's files, whichever version — one saved
    before the name carried it too."""
    return re.compile(rf"{re.escape(archive)}(-\d{{8}}-\d{{6}})?\.tar\.bz2")


def download(version: str, archive: str = _DEFAULT_ARCHIVE,
             progress_cb: ProgressCb = _noop, hold: Hold = NO_HOLD,
             expected: Optional[str] = None) -> str:
    """Resumable streaming download of ``{archive}.tar.bz2`` for ``version``
    (dump_common.download_resumable: Range resume, stuck-slow reconnect, the
    mirror and MetaBrainz's server behind it), verified against its SHA-256
    before anything reads it. The version in the file name is what makes the
    resume safe: under one fixed name an older dump's interrupted download was
    resumed with a newer dump's bytes, and the spliced archive failed mid-load
    (2026-10-20). Bytes that are not the version's are thrown away and all of
    it is fetched again: a file begun before this, which may have been spoiled
    on this disk, from both, and then from MetaBrainz's server alone. Not its
    bytes either: the version is refused (dump_common.refusing).
    ``expected``: that checksum, where the caller asked for it already."""
    path = _dump_path(archive, version)
    # Before the 8 GB, not after
    expected = expected or answered(lambda: expected_sha256(version, archive), hold)
    discard_other_versions(_DATA, _any_version(archive), path)
    ours, theirs = (f"{source}/{version}/{archive}.tar.bz2" for source in (_MIRROR, _METABRAINZ))
    fetch = partial(download_resumable, path=path, progress_cb=progress_cb, label=f"MB {archive}",
                    attempts=_TRIES, hold=hold)
    for _ in range(2 if os.path.exists(path) else 1):
        with _offered(version):
            fetch(ours, behind=[theirs])
        try:
            return verified(path, expected, progress_cb, hold)
        except BadArchive as e:
            logger.warning("MB %s: %s, fetched again", version, e)
    with _offered(version):
        fetch(theirs)
    with refusing(REFUSED_KEY, version, path):
        return verified(path, expected, progress_cb, hold)


# ── streaming load ───────────────────────────────────────────────────────────

# Cross-process "reload in flight" signal, a readers-writer lock: stream_load
# (and delete_dump) hold this advisory lock EXCLUSIVE for the whole pass;
# everything that reads or adds to mb_* — canon runs, the
# discography reconcile's probe, slice import and slice serving — takes it
# SHARED and backs off while the loader holds it (half-loaded mb_* tables would
# read as an empty discography and strip phantom shelves). Readers never
# exclude one another: when canon runs held it exclusive, every reconcile
# beside them read "a load is running" and stopped. DB-level so it works no
# matter which process (backend thread, docker exec, launcher) runs the load.
MB_LOAD_LOCK_KEY = 0x6D626C64  # "mbld"
# The version one of whose archives was no good (dump_common.refusing), until a
# load ends well. A restore takes it away too (node_backup.DUMP_REFUSED)
REFUSED_KEY = "musicbrainz.dump_refused"


def _ensure_schema(cur, tables) -> None:
    for table, _ in tables:
        cur.execute("SELECT to_regclass(%s)", (table,))
        if cur.fetchone()[0] is None:
            raise RuntimeError(f"table {table} missing — apply mb_* DDL from 001_initial.sql")


# ── index drop/rebuild around COPY (dump_common) ─────────────────────────────
# COPY into indexed tables maintains every index row-by-row — on this dump
# that is ~10 GB of btree+GIN (mb_track alone: 3.5 GB across 4 indexes, and the
# trigram GINs on mb_artist/mb_release_group are the worst per-row cost).
# Copying into a table without them and building after the COPY replaces
# incremental maintenance with sorted bottom-up builds (parallel on
# PG18, GIN included) — several times faster end-to-end and yields compact
# indexes. Readers seq-scan meanwhile; the advisory lock already serializes
# every mb_* writer (slice imports block on it, reconcile skips).

# Fraction of a table's progress weight spent in COPY; the rest is the rebuild.
_COPY_FRAC = 0.75


# The schema of MusicBrainz's that TABLES and our mb_* columns are of, by its
# own number: an archive names its own in a member before its tables. One of
# another number is looked at table by table (_look): a number left behind here
# costs that look at each load, and nothing else
SCHEMA_SEQUENCE = 31


# The files a load keeps in _DATA: its archives, whatever the version, and the
# members parked beside them until their dependency lands (_spool_names)
_ARCHIVES = "*.tar.bz2"


def _spool_names() -> Tuple[str, str]:
    """The names, as globs, of what this database's loads park in _DATA. A
    launcher and a Docker node of one checkout have that folder in common, and
    what the one's load is reading is no leftover of the other's: a name says
    whose it is. The second is that of 0.3.21 and before, which does not."""
    from db_pool import db_query_one
    whose = db_query_one("SELECT system_identifier || '-' || oid AS whose FROM pg_control_system(), pg_database "
                         "WHERE datname = current_database()")["whose"]
    return f"spool_{whose}_*.tsv", "spool_mb_*.tsv"


def _spools() -> list:
    return [path for name in _spool_names() for path in glob.glob(os.path.join(glob.escape(_DATA), name))]


def _saved_ddl_path(archive: str) -> str:
    return os.path.join(_DATA, f"indexes_{archive}.json")


def _lost_indexes(conn, archive: str) -> Dict[str, Dict[str, str]]:
    """{table: {name: DDL}}: the indexes a load of `archive` dropped and did
    not build again."""
    known = {table for table, _ in TABLES}
    saved = {table: indexes for table, indexes in saved_index_ddl(_saved_ddl_path(archive)).items()
             if table in known}
    live = live_index_ddl(conn, saved)
    lost = {table: {name: ddl for name, ddl in indexes.items() if name not in live[table]}
            for table, indexes in saved.items()}
    return {table: indexes for table, indexes in lost.items() if indexes}


def load_cut() -> Optional[Dict]:
    """The full load this node began and has not ended (LOADING_KEY):
    {"version", "sha256": {archive: its checksum}, "held"}. A cut one where no
    load runs. No version: `mend` found it, cut under a release that kept no
    record."""
    from db_pool import db_query_one
    row = db_query_one("SELECT value FROM user_settings WHERE key = %(k)s", {"k": LOADING_KEY})
    return row["value"] if row else None


def _waited_for_us() -> Optional[Dict]:
    """The version whose columns the Sautium that fetched it did not know
    (dump_common.NewerFormat), and which another one now reads: as load_cut."""
    from db_pool import db_query_one
    row = db_query_one("SELECT value FROM user_settings WHERE key = %(k)s", {"k": REFUSED_KEY})
    bad = row["value"] if row else {}
    return bad if bad.get("sha256") and bad["newer_than"] != dump_common.SAUTIUM else None


def cut_on_disk() -> Optional[Dict]:
    """load_cut, or a version that waited for this Sautium, where its archives
    are all on the disk: it is finished with no network asked."""
    cut = load_cut() or _waited_for_us()
    here = cut and cut["version"] and all(os.path.exists(_dump_path(a, cut["version"])) for a in _archives())
    return cut if here else None


def refused(bad: Dict, version: str) -> bool:
    """Whether the night leaves the mirror's `version` for what the record of a
    refusal says: it, or one newer than the mirror's, had from MetaBrainz's own
    server, was no good here."""
    return bad["version"] >= version


def cut_short() -> bool:
    """Whether a load was cut by the end of its process. What it left to mend
    says it too — of a load of added tables, or of one cut before the record
    was kept."""
    return load_cut() is not None or to_mend()


def to_mend() -> bool:
    """Whether a load left the database something to put right (mend): one
    that was cut, or that failed in a process that lives on."""
    return bool(standing(_working_tables()) or _spools()) or indexes_lost()


def _working_tables() -> list:
    """Where a load copies a table's new rows (stream_load)."""
    return [f"{table}_loading" for table, _ in TABLES]


def indexes_lost() -> bool:
    """Whether a table stands without indexes a load took from it."""
    from db_pool import get_conn
    with get_conn() as conn:
        return any(_lost_indexes(conn, archive) for archive in _archives())


def mend(progress_cb: ProgressCb = _noop) -> None:
    """What a cut load left put right: its working tables and the raw text it
    had parked (stream_load's spool) go, for the pass that made them is gone,
    and the indexes it dropped and did not build again are built, on whatever
    rows their table holds. Nothing else of the load is done here: this needs
    no network and little of the disk, and a table without its indexes is read
    whole at each lookup until then."""
    from db_pool import get_conn
    dump_common.drop_working(MB_LOAD_LOCK_KEY, _working_tables(), _spools())
    for archive in _archives():
        if not os.path.exists(_saved_ddl_path(archive)):
            continue
        with get_conn() as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_lock(%s)", (MB_LOAD_LOCK_KEY,))
            try:
                lost = _lost_indexes(conn, archive)
                if lost:
                    # A load that put a table in place and wrote no record: cut under
                    # 0.3.19 or before, or one of added tables. The first left a
                    # catalogue of two versions, and its marker says one: until a
                    # whole load ends nothing is to be signed from it
                    with conn.cursor() as cur:
                        cur.execute("INSERT INTO user_settings (key, value) SELECT %s, %s::jsonb WHERE EXISTS "
                                    "(SELECT 1 FROM user_settings WHERE key = 'musicbrainz.db_version') "
                                    "ON CONFLICT (key) DO NOTHING",
                                    (LOADING_KEY, json.dumps({"version": None, "sha256": {}})))
                for i, (table, ddl) in enumerate(lost.items()):
                    logger.warning("%s: %d index(es) a load that was cut had not built are built now: %s",
                                   table, len(ddl), ", ".join(ddl))

                    def _on_frac(frac, _i=i, _t=table):
                        progress_cb({"phase": "indexing", "table": _t,
                                     "pct": min(99, round((_i + frac) / len(lost) * 100))})
                    rebuild_indexes(conn, ddl, _on_frac, live=progress_cb)
            finally:
                unlock_all(conn)
        # The live catalogs hold them all again: a load to come reads them
        # there. Another process's, waited for here, took the file itself
        Path(_saved_ddl_path(archive)).unlink(missing_ok=True)


class _UnpackerEnded(RuntimeError):
    """The process that unpacks an archive ended before its end: the system
    stopped it, or gave it no memory or thread."""


@contextmanager
def _unpacked(path: str, in_process: bool, hold: Hold):
    """The archive at `path` as a stream of its members, one of its own that
    breaks being the archive's fault (`reading`); read no further once the
    load is cancelled. A stream that ends early because who unpacks it ended
    says nothing of the archive: _UnpackerEnded."""
    decomp = None if in_process else _decompressor()
    proc = subprocess.Popen(decomp + [path], stdout=subprocess.PIPE) if decomp else None
    source = proc.stdout if proc else open(path, "rb")
    tar = None
    try:
        with reading(path):
            tar = tarfile.open(fileobj=ProgressReader(source, lambda _: hold.cancelled()),
                               mode="r|" if proc else "r:bz2")    # Python's bz2, on one thread
            yield tar
    except BadArchive as e:
        if proc and not source.read(1) and proc.wait():
            raise _UnpackerEnded(f"{os.path.basename(decomp[0])} ended ({proc.returncode}) "
                                 f"as it unpacked {os.path.basename(path)}") from e
        raise
    finally:
        if tar:
            tar.close()
        source.close()
        if proc:
            proc.terminate()
            proc.wait()


def _by_any_unpacker(archive: str, version: str, read: Callable[[bool], None],
                     sums: Optional[Dict[str, str]] = None) -> None:
    """`read` of an archive whose bytes are the mirror's; where its unpacker,
    on every core and in gigabytes of memory, ended, once more by Python's own
    (`read` hears which)."""
    with refusing(REFUSED_KEY, version, _dump_path(archive, version), checked=True, sums=sums):
        try:
            read(False)
        except _UnpackerEnded as e:
            logger.warning("%s: unpacked anew by Python's own bz2", e)
            read(True)


def _look(archive: str, version: str, progress_cb: ProgressCb, hold: Hold, in_process: bool) -> None:
    """NewerFormat, where a table of the archive has not the columns of ours,
    before any changes place (B-669): seen as each was copied, those before it
    were of the new version by then, and a catalogue of two serves no peer
    until a Sautium that knows them. An archive of the schema we know is read
    no further than the number that says so; of any other, its tables are
    unpacked twice."""
    from db_pool import db_query
    tables = _archive_tables(archive)
    ours = {r["table_name"]: r["n"] for r in db_query(
        "SELECT table_name, count(*) AS n FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = ANY(%(t)s) GROUP BY 1", {"t": [t for t, _ in tables]})}
    left = {f"mbdump/{m}": ours[t] for t, m in tables}
    with _unpacked(_dump_path(archive, version), in_process, hold) as tar:
        for member in tar:
            if member.name == "SCHEMA_SEQUENCE" and tar.extractfile(member).read().strip() == b"%d" % SCHEMA_SEQUENCE:
                return
            if member.name in left:
                hold()
                progress_cb({"phase": "verifying"})
                row = tar.extractfile(member).readline()
                columns = left.pop(member.name)
                if row:
                    known_columns(row, columns)
                if not left:
                    return
        raise BadArchive(f"{archive} lacks {', '.join(left)}")


def _load_archive(archive: str, version: str, progress_cb: ProgressCb, *, first: bool = False, **kw) -> None:
    """stream_load of an archive, `_by_any_unpacker`. ``first``: the node
    holds no dump, so what a pass that ended brought gives its room to the
    next (stream_load's `anew`)."""
    _by_any_unpacker(archive, version, lambda again: stream_load(
        archive, version, progress_cb, **({**kw, "anew": first, "in_process": True} if again else kw)))


def _beside(table: str, name: str, statement: str) -> str:
    """A key's DDL for `{table}_loading`, under a name that is free while the
    table it replaces holds the key's own."""
    return re.sub(rf"\b({name}|{table})\b", r"\1_loading", statement)


def stream_load(archive: str, version: str,
                progress_cb: ProgressCb = _noop,
                tables: Optional[list] = None, locked: bool = False,
                hold: Hold = NO_HOLD, anew: bool = False, in_process: bool = False,
                last: bool = False) -> Dict[str, int]:
    """Decompress ``{archive}.tar.bz2`` of ``version`` once and pipe each
    member belonging to that archive straight into ``COPY`` — no extracted
    files, indexes dropped for the COPY and rebuilt per table. ``tables``
    narrows the pass to a subset of the archive's (table, member) pairs — how
    tables added to TABLES after a dump landed are loaded without redoing the
    rest. ``locked``: the caller holds MB_LOAD_LOCK_KEY already (a full load,
    `load_lock`), so this pass takes it no second time. ``hold`` is asked
    before each table and each ANALYZE — between transactions, under the load
    lock: the readers back off while it is held as they do for the whole
    load, and releasing it between tables would show them a dump half one
    version and half the next. Never between a table's COPY and its last
    index: a wait there lasts as long as the quiet hours, and a machine
    switched off in it left the table without them. A backup under way is
    waited for there, before the change of place: the old table stands whole
    until then. ``anew``: the first load of a node without the dump was cut,
    and each table is emptied of what that one brought before its rows come
    again: twice at once, the largest does not fit the disk the load was let
    onto, and nobody's whole catalogue is taken away. It stays empty until its
    own load is in, a wait for a backup included, or for good where that never
    is; so the ledger of the slices taken from peers goes in the transaction
    that empties it, and they are asked again for what it had of them.
    ``last``: no pass of the load comes after this one, and with its last
    table in place nothing is left to stop: the indexes of a table in use are
    built whatever is asked, and the load is done, not one to go on with.
    Returns ``{table: load_order}``."""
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

    park = _spool_names()[0]
    counts: Dict[str, int] = {}
    spooled: list = []   # (table, path, size) parked until their dependency lands
    t0 = time.monotonic()
    try:
        with _unpacked(path, in_process, hold) as tar, get_conn() as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                _ensure_schema(cur, tables)
            try:
                # Session-level lock on a POOLED connection — must be
                # released explicitly (finally below), not on conn close: a
                # Cancel may come as it is taken, and leave the session alive.
                if not locked:
                    with hold.ended_by(ending(conn)), conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_lock(%s)", (MB_LOAD_LOCK_KEY,))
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
                    keys = {name: stmt for name, stmt in ddl[table].items() if is_key(stmt)}
                    plain = {name: stmt for name, stmt in ddl[table].items() if name not in keys}

                    def _on_frac(built, _w=w, _c=cum_w, _t=table, _n=len(ddl[table]) or 1):
                        part = _COPY_FRAC + (1 - _COPY_FRAC) * min(built / _n, 1.0)
                        progress_cb({"phase": "indexing", "table": _t,
                                     "pct": min(99, round((_c + _w * part) * 100))})
                    # Nobody reads the new rows before their change of place: up to
                    # it a Cancel ends this session where it stands. The indexes after
                    # it are those of a table in use, and are built to the last
                    with hold.ended_by(ending(conn)):
                        if anew:
                            with change_place(conn, progress_cb) as cur:
                                cur.execute(f"TRUNCATE {table}")
                                cur.execute("DELETE FROM mb_slice_fetches")
                        with conn.cursor() as cur:
                            # Copied beside the live table, which is locked for
                            # the change of place alone: a TRUNCATE held
                            # everyone who reads it — a person's Play asks for an
                            # artist's other names — for the whole COPY (B-626).
                            # Made in the COPY's own transaction: only there does
                            # wal_level=minimal skip the log and FREEZE hold.
                            # Frozen rows are every session's at once, one's with
                            # an older snapshot too, and none sees a part of them:
                            # the live name is this table's only after the COPY's
                            # commit, under a lock whoever read the old one keeps
                            # from it. Committed before the change of place, since
                            # that commit puts the whole table on the disk. A load
                            # cut before the change of place leaves it to the next,
                            # whose DROP is no part of the COPY: whoever asks what
                            # that table takes would wait to its end.
                            cur.execute(f"DROP TABLE IF EXISTS {table}_loading")
                            cur.execute("BEGIN")
                            cur.execute(f"CREATE TABLE {table}_loading "
                                        f"(LIKE {table} INCLUDING ALL EXCLUDING INDEXES)")
                            cur.execute(f"SELECT * FROM {table}_loading LIMIT 0")
                            copy_rows(cur, f"COPY {table}_loading FROM STDIN WITH (FREEZE)", reader, path,
                                      len(cur.description))
                            cur.execute("COMMIT")
                        if keep:
                            logger.info("%s: kept %d of %d rows", table,
                                        reader.kept, reader.seen)
                        # The keys before the change of place: a constraint wants
                        # its table alone too, and there is one such moment for a
                        # table's readers, one wait for a backup
                        rebuild_indexes(conn, {name: _beside(table, name, stmt) for name, stmt in keys.items()},
                                        lambda frac: _on_frac(frac * len(keys)))
                        with change_place(conn, progress_cb) as cur:
                            cur.execute(f"DROP TABLE {table}")
                            cur.execute(f"ALTER TABLE {table}_loading RENAME TO {table}")
                            for name in keys:
                                cur.execute(f"ALTER TABLE {table} RENAME CONSTRAINT {name}_loading TO {name}")
                            # The table dropped takes the assistant's grant along
                            db_init.grant_assistant_read(cur, table)
                            cur.execute("UPDATE user_settings SET value = jsonb_set(value, '{changed}', 'true') "
                                        "WHERE key = %s", (LOADING_KEY,))
                            if last and len(counts) + 1 == expected:
                                hold.finishing()
                            else:
                                hold.before_commit()
                    rebuild_indexes(conn, plain, lambda frac: _on_frac(len(keys) + frac * len(plain)))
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
                        spath = os.path.join(_DATA, park.replace("*", table))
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
            if len(counts) != expected:
                raise BadArchive(f"loaded only {len(counts)}/{expected} tables from {archive}")
    finally:
        # A spool serves only the pass that wrote it: a failed pass must not
        # leave a gigabyte of raw member text behind.
        for _, spath, _ in spooled:
            try:
                os.remove(spath)
            except FileNotFoundError:
                pass

    progress_cb({"phase": "analyzing"})
    with get_conn() as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            # Per table (not one statement) so multi-minute ANALYZE over 26 GB
            # moves the bar instead of freezing at the loading pct.
            for i, (t, _) in enumerate(tables):
                hold()
                progress_cb({"phase": "analyzing", "table": t,
                             "pct": round(i / len(tables) * 100)})
                cur.execute(f"ANALYZE {t}")
    # Every table is loaded and re-indexed — the crash-file has served its
    # purpose (a future load re-snapshots the live catalogs).
    try:
        os.remove(_saved_ddl_path(archive))
    except FileNotFoundError:
        pass
    logger.info("stream_load %s done in %.0fs", archive, time.monotonic() - t0)
    return counts


# ── orchestrator ─────────────────────────────────────────────────────────────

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
    """Full update: pick the version (latest_version), download if needed,
    stream-load, stamp the VERSION marker; ``hold`` is where it gives way to
    the music. A full load that was cut is finished first, from the archives it
    left on the disk where they are whole, the network not asked: a newer
    version is the next check's. Where they are not, it takes the newest. A
    version nobody has any more, or not as MetaBrainz signed it, gives its
    place to another, once.
    Returns ``{version, loaded, skipped_download}``."""
    try:
        return _load_newest(latest_version, progress_cb, force, hold)
    except NotOffered as gone:
        logger.warning("MB dump: %s, another is asked for", gone)
        return _load_newest(partial(latest_version, gone.version), progress_cb, force, hold)


def _load_newest(newest: Callable[[], Optional[str]], progress_cb: ProgressCb, force: bool, hold: Hold) -> Dict:
    progress_cb({"phase": "checking"})
    cut, here = load_cut(), cut_on_disk()
    version = here["version"] if here else answered(newest, hold)
    if not version:
        raise ConnectionError("could not reach a server that has the MusicBrainz database")

    # "Up to date" keys on the VERSION marker + DB contents, NOT the archive —
    # which is deleted after each successful load — so a re-"Update" on the
    # current version does nothing instead of re-downloading 8 GB. Nor does the
    # mirror's take the place of a newer one, had from MetaBrainz's own server.
    held = loaded_version() or ""
    if not cut and held >= version and not (force and held == version) and stats().get("loaded"):
        version = held
        missing = missing_tables()
        if not missing:
            progress_cb({"phase": "done", "version": version})
            return {"version": version, "loaded": True, "up_to_date": True}
        # Tables added to TABLES since this dump landed: fetch the same
        # version's archives again and load just those — the rest of the
        # dump is untouched, so none of the post-load refreshes below apply.
        # (A dump older than the newest takes the full path, which loads
        # everything, the new tables included.)
        logger.info("MB dump %s is current but lacks %s — loading those",
                    version, missing)
        asked = {a: added for a in _archives() if (added := [t for t in _archive_tables(a) if t[0] in missing])}
        for archive, added in asked.items():
            path = download(version, archive, progress_cb, hold)
            _load_archive(archive, version, progress_cb, tables=added, hold=hold, last=archive == list(asked)[-1])
            try:
                os.remove(path)
            except OSError:
                pass
        from db_pool import db_execute
        db_execute("DELETE FROM user_settings WHERE key = %(k)s", {"k": REFUSED_KEY})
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
        # The node holds every wire table again → it is a dump source again:
        # the peer surfaces serve it and the DHT announces it from this event
        db_execute("NOTIFY sautium_mb_sources")
        db_execute("NOTIFY sautium_mb_dump")
        progress_cb({"phase": "done", "version": version})
        return {"version": version, "loaded": True, "up_to_date": False,
                "added": missing}

    with load_lock(MB_LOAD_LOCK_KEY, hold) as take_lock:
        if not _full_load(version, progress_cb, take_lock, hold, here["sha256"] if here else None, force):
            progress_cb({"phase": "done", "version": version})
            return {"version": version, "loaded": True, "up_to_date": True}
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
    # The dump's aliases name pictures in the library's folders, and its
    # credits say which namesake a row shows: skipped while it loaded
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


def _is_loaded(version: str) -> bool:
    """Whether this database holds `version` whole, or a newer one."""
    from db_pool import db_query_one
    return (stats()["loaded"] and load_cut() is None and db_query_one(
        "SELECT 1 AS x FROM user_settings WHERE key = 'musicbrainz.db_version' AND value #>> '{}' >= %(v)s COLLATE \"C\"",
        {"v": version}) is not None)


def _full_load(version: str, progress_cb: ProgressCb, take_lock: Callable[[], None],
               hold: Hold = NO_HOLD, on_disk: Optional[Dict[str, str]] = None, force: bool = False) -> bool:
    """Every archive of `version` loaded, the post-load refreshes, and the
    completion marker — under the load lock from the first COPY on. Every
    archive is downloaded and verified before the lock is taken: a wait for
    the music there keeps nothing from the readers. ``on_disk``: the
    checksums of the archives a load that was cut left whole — read again,
    for a power cut may take the end of a file just written, and nothing is
    fetched. Every archive is looked at before the lock too (_look), unless a
    cut load left the tables of two versions already. A cut load begins anew: which tables it had loaded is not kept,
    for a node without the dump may have taken peers' slices beside them.
    False where another process loaded the version while this one waited for
    the lock, and it is not loaded again (unless ``force``)."""
    if on_disk:
        paths = [verified(_dump_path(archive, version), on_disk[archive], progress_cb, hold)
                 for archive in _archives()]
        sums = on_disk
    else:
        sums = {archive: answered(lambda: expected_sha256(version, archive), hold) for archive in _archives()}
        paths = [download(version, archive, progress_cb, hold, sums[archive])   # resumes this version's partial
                 for archive in _archives()]
    if load_cut() is None:
        for archive in _archives():
            _by_any_unpacker(archive, version, lambda again: _look(archive, version, progress_cb, hold, again), sums)
    take_lock()
    if not force and _is_loaded(version):
        for path in paths:
            Path(path).unlink(missing_ok=True)
        return False
    from db_pool import db_execute
    held, again = stats(), load_cut() is not None
    record_load(LOADING_KEY, version, sums, held["begun_bytes"], paths)
    try:
        for archive in _archives():
            # The record stays where it fails, for the tables may hold two versions by now
            _load_archive(archive, version, progress_cb, first=not held["loaded"], locked=True, hold=hold,
                          anew=again and not held["loaded"], last=archive == _archives()[-1])
    except dump_common.Cancelled:
        # No table had changed place: the version held is whole, and this node
        # serves it on, however long the person leaves the load at that. Who
        # read of it meanwhile found a cut one, and hears it as of a load's end
        if not again:
            db_execute("DELETE FROM user_settings WHERE key = %(k)s AND value -> 'changed' IS NULL", {"k": LOADING_KEY})
            db_execute("NOTIFY sautium_mb_dump")
        raise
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
    write_whole(Path(VERSION_PATH), version.encode(), mode=0o644)
    # Completion marker IN THE DB — the per-DSN truth that a FULL load
    # finished here. The VERSION file alone can't carry that: it is shared
    # between runtimes on a dev host, and slice imports populate mb_artist
    # on dump-less nodes (see mb_slice_queries.DB_VERSION_KEY).
    # In its transaction, every owned artist is due again: what the canon
    # decided on a minute's slices, or on an older dump, is decided again on
    # this one (the post-load pass and every pass after it take them by their
    # watermark; MASTER-PI F26)
    from canon.content import WAKE_OWNED_SQL
    from db_pool import transaction
    with transaction() as cur:
        cur.execute(
            "INSERT INTO user_settings (key, value) VALUES "
            "('musicbrainz.db_version', %s::jsonb) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (json.dumps(version),))
        cur.execute("DELETE FROM user_settings WHERE key = ANY(%s)", ([LOADING_KEY, REFUSED_KEY],))
        cur.execute(WAKE_OWNED_SQL)
        woken = cur.rowcount
    logger.info("MB dump %s marked loaded; %d owned artist(s) due for the canon again", version, woken)
    # Reclaim the archives — the data now lives in the DB, and a future
    # update re-downloads the (newer) version anyway.
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            pass
    # Genres aren't in the dump archives: the curated vocabulary is asked of the
    # web service, queued for the one consumer of MusicBrainz's pace — asked
    # again after a pause or a failure until it is stored, and the albums'
    # genres derived again under it then, the marker being written
    # (mb_answers.ask_genre_list). Until 2026-12-01 asked once, before the
    # derive above: a pause left the node without it until the next load.
    import mb_answers
    mb_answers.ask_genre_list()
    return True


def load_genre_list(progress_cb: ProgressCb = _noop) -> int:
    """Populate mb_genre from MusicBrainz's curated genre vocabulary
    (ws/2/genre/all). Genres aren't in the streamed dump archives (they live in
    the 8 GB core, not worth re-fetching for a ~2k-row static list). Names only —
    that's all the genre filter needs (tag.name ∈ genre.name). Idempotent."""
    import musicbrainz
    from psycopg2.extras import execute_values
    from db_pool import transaction
    # Through the one client: its pace, its User-Agent and its failure kinds,
    # beside every other question this node asks MusicBrainz.
    names = musicbrainz.genre_names()
    with transaction() as cur:
        # Not a TRUNCATE, which would wait for a backup under way with every
        # reader of the list behind it
        cur.execute("DELETE FROM mb_genre")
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
    for) and no dump. Read at each tick of a load: what the load fills beside
    its tables is asked nothing here (working_bytes)."""
    from db_pool import db_query_one
    by = table_stats([t for t, _ in TABLES])
    size = sum(t["bytes"] for t in by.values())
    # Tables with no rows behind a COMPLETED load here — the ones added to
    # TABLES after this dump landed (the url tables, 2026-09-17). Keyed on the
    # in-DB marker, not the VERSION file: on a dev host the file is shared
    # with a launcher whose own PG holds no dump, and every table would read
    # as missing there. The loader ANALYZEs after COPY, so reltuples is exact.
    full_load_here = db_query_one(
        "SELECT 1 AS x FROM user_settings WHERE key = 'musicbrainz.db_version'") is not None
    missing = ([t for t, _ in TABLES if by.get(t, {}).get("est_rows", 0) <= 0]
               if full_load_here else [])
    loaded, cut = full_load_here and by.get("mb_artist", {}).get("est_rows", 0) > 0, load_cut()
    archives = dump_common.bytes_of(_DATA, _ARCHIVES)
    return {
        "loaded": loaded,
        "version": loaded_version(),
        "total_records": sum(t["est_rows"] for t in by.values()),
        "size_bytes": size,
        "tables": len(by),
        "missing_tables": missing,
        # A load begun and not ended: where none runs now it was cut. One that
        # never came to a table left no record: its archives tell of it
        "cut": cut is not None or not loaded and archives > 0,
        # ...and whether it had come to its tables
        "load_cut": cut is not None,
        # What a download brought and no load has taken yet
        "kept_bytes": archives,
        # What size_bytes was as the last load that has not ended began (disk_budget)
        "begun_bytes": dump_common.begun_with(size, loaded, cut),
        # What the catalogue actually holds, for the UI to name. Same free
        # reltuples read as the totals above — the loader ANALYZEs each table
        # after the bulk COPY and nothing writes to them afterwards, so these
        # match count(*) exactly (verified: 4,386,143 / 2,921,591).
        "catalogue": {
            "albums":     by.get("mb_release_group", {}).get("est_rows", 0),
            "artists":    by.get("mb_artist", {}).get("est_rows", 0),
            "recordings": by.get("mb_recording", {}).get("est_rows", 0),
        },
    }


def missing_tables() -> list:
    """The TABLES this node's completed dump lacks — see stats()."""
    return list(stats().get("missing_tables") or [])


def working_bytes() -> int:
    """What a load's working tables take beside the ones in use."""
    return sum(t["bytes"] for t in table_stats(_working_tables()).values())


def to_write() -> Tuple[int, int]:
    """What a load queued or running has still to add (dump_common.to_write)."""
    return dump_common.to_write(SIZES, _DATA, (_ARCHIVES, *_spool_names()), stats()["size_bytes"] + working_bytes())


def _brought(held: Dict) -> int:
    """What a load that has not ended put into the database so far, of `held` (stats)."""
    return max(0, held["size_bytes"] - held["begun_bytes"]) + working_bytes()


def cut_bytes(held: Dict) -> int:
    """What a load that was cut has on the disk: its archives, what it parked
    beside them and what it brought."""
    return sum(dump_common.bytes_of(_DATA, p) for p in (_ARCHIVES, *_spool_names())) + _brought(held)


def disk_budget(*ahead) -> Dict:
    """Is there room for the dump (dump_common.disk_budget)? The archive and
    the Postgres datadir are the two big consumers.

    Fresh install peak = archive + loaded tables coexisting through
    stream-load. A table that holds rows already gives its space to the new
    ones only when they commit, so the largest is there twice: over a whole
    dump, beside what the new one is larger by; over a part of one, before the
    tables still missing are — so the larger of the two, not both. All of it
    as the load found the tables, one that was cut too: what that one brought
    is its own (stream_load's `anew`)."""
    held = stats()
    begun_gb = held["begun_bytes"] / 1e9
    to_come, twice = max(0.0, SIZES.tables - begun_gb), min(SIZES.twice, begun_gb)
    return dump_common.disk_budget(SIZES, _DATA, (_ARCHIVES, *_spool_names()),
                                   to_come + twice if held["loaded"] else max(to_come, twice),
                                   _brought(held), ahead)


def delete_kept() -> int:
    """The archives a download left, removed; the bytes freed. The tables, and
    the record of a load that was cut in them, stay."""
    return dump_common.remove_files(_DATA, _ARCHIVES)


def delete_dump() -> Dict:
    """Remove the local dump: TRUNCATE the mb_* tables, drop the VERSION
    marker and the downloaded archives. The reverse of the wizard's opt-in —
    what makes a pre-ticked default fair.

    Sliced facts imported from peers live in the same tables and go with
    them; mb_slice_fetches is cleared too, so those names re-open for
    fetching instead of staying closed against data that is gone. Held
    under the loader's advisory lock — never mid-load — and refused while a
    backup is made (dump_common.empty_tables)."""
    import shutil

    from db_pool import db_execute, get_conn
    freed = stats().get("size_bytes", 0)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (MB_LOAD_LOCK_KEY,))
            if not cur.fetchone()[0]:
                raise RuntimeError("a dump load is running")
            try:
                with empty_tables(conn) as cur:
                    cur.execute("DROP TABLE IF EXISTS " + ", ".join(_working_tables()))
                    cur.execute("TRUNCATE " + ", ".join(t for t, _ in TABLES))
                    cur.execute("DELETE FROM mb_slice_fetches")
                    cur.execute("DELETE FROM mb_slice_blobs")
                    cur.execute("DELETE FROM user_settings WHERE key = ANY(%s)",
                                (["musicbrainz.db_version", LOADING_KEY, REFUSED_KEY],))
            finally:
                unlock_all(conn)
    # What a load that was cut took from the tables: peers' slices land in
    # them from here on
    mend()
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
