"""
MB dump slice importer — the requester half of P2P canonicalization.

Fetches raw mb_* rows for a batch of artist names from a peer that holds the
dump or re-serves slices (POST /api/mb/slice) and inserts them into the local
mb_* tables. Facts only: all matching/canon logic runs locally afterwards —
the caller triggers the backend's POST /canonicalize once per run, which flips
mb_backend.LOCAL_DUMP on the first imported slice and feeds the canon, whose
irreversible decisions are re-made on MusicBrainz's own answers
(backend/canon/confirm.py).

Any node holding a dump may author a slice, so each one is taken on its
author's certificate and on its content, never on the key alone
(desktop/p2p/slice_trust.py): a convicted author's slices, or a quarantined
peer's answers, are refused; a slice whose rows reach outside its own subtree
is refused whole and proves its author false; a slice one of whose artist,
group, release or recording rows carries another MBID on an id held here — or
whose artist or group row carries, under another id, an MBID held here — lands
none of its rows until MusicBrainz's answers settle the clash (in the other
tables the held row stays and the rest lands). What was imported is indexed —
its author, the peer that passed it (by the key its TLS channel proved), the
MBIDs it is about.

Idempotent: every insert is ON CONFLICT DO NOTHING (001_initial.sql guarantees
a unique index on each shipped table), and mb_slice_fetches records every
queried name — including zero-match, which is a closed-world answer, not a
retry. An answer closes the name for the dump it was cut from: a later one is
asked for when an event of the node's own has outrun it
(mb_slice_queries.outdated_names), and takes the held one's place only where it
lacks nothing the held one says (_held_stays). A later FULL dump load TRUNCATEs the
slices away and supersedes them.
"""

import gzip
import hashlib
import logging
import re
from datetime import datetime, timedelta
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple
from uuid import UUID

import psycopg2
import psycopg2.extras

from desktop.api_client import BackendAPIClient
from desktop.p2p import mb_asks, slice_trust, wire
from desktop.p2p.mb_slice_queries import (MB_LOAD_LOCK_KEY, PROTOCOL_VERSION,
                                          RESERVE_BLOB_MAX_GZ, SLICE_TABLES, TABLE_ROW_LIMITS,
                                          VOICE_LINK_TYPES, addr_uuid,
                                          bandcamp_page, listed_unheld, local_only,
                                          name_key as lower_key, name_spellings,
                                          store_slice_blob,
                                          verify_slice_entry)

_URL_COL = SLICE_TABLES["mb_url"].index("url")
_URL_ID_COL = SLICE_TABLES["mb_url"].index("id")
_LINK_URL_COL = SLICE_TABLES["mb_l_release_url"].index("entity1")   # both link tables: one column list
_LINK_ID_COL = SLICE_TABLES["mb_link"].index("id")
_LINK_TYPE_COL = SLICE_TABLES["mb_link"].index("link_type")
_ATTRIBUTE_LINK_COL = SLICE_TABLES["mb_link_attribute"].index("link")
_REL_LINK_COL = SLICE_TABLES["mb_l_artist_recording"].index("link")   # both relation tables: one column list

# The tables whose row ids a clash is judged in, and the kind MusicBrainz
# answers their MBIDs by: a row whose id is held here under another MBID —
# MusicBrainz never reuses an id, so one of the two is false, and its web
# service tells which MBID it knows. An artist's or a group's MBID held here
# under another id is one too (one MBID has one row): MusicBrainz's answer for
# the MBID tells by the rows' names. In every other table (dictionaries,
# credits, media, tracks, urls) there is nothing it can be asked about: the
# held row stays and the rest of a slice lands.
_CLASHING = {"mb_artist": "artist", "mb_release_group": "release_group",
             "mb_release": "release", "mb_recording": "recording"}
_NAMED = ("mb_artist", "mb_release_group")
# An honest dump never clashes: a blob with more clashes than this loses
# them all without a question — a forger's rows are no reason for MusicBrainz's
# questions, nor for a rebuild's.
CLASHES_ASKED = 3
# Of an answer that won those against the held one, the clashes asked about at
# once, a question or two each: the name waits a run for every such lot, and the
# few answers of one author that are asked about (slice_trust.asked_about) are
# spent on it. Behind everything else MusicBrainz is asked.
_CLASHES_AT_ONCE = 500

# The column kinds of the slice tables (001_initial.sql), what a cell must be
# before it reaches SQL: an MBID in its canonical form, a string PostgreSQL
# stores, a timestamp it parses, a boolean, or an integer its column holds.
_TEXT_COLUMNS = frozenset({"name", "sort_name", "comment", "locale", "join_phrase", "description",
                           "number", "barcode", "url", "entity0_credit", "entity1_credit"})
_TIME_COLUMNS = frozenset({"created", "last_updated"})
_BOOL_COLUMNS = frozenset({"ended", "primary_for_locale", "is_data_track", "video"})
_SMALLINT_COLUMNS = frozenset({"begin_date_year", "begin_date_month", "begin_date_day",
                               "end_date_year", "end_date_month", "end_date_day",
                               "date_year", "date_month", "date_day", "artist_count", "quality",
                               ("mb_artist_credit_name", "position")})


_MAX_UTC_OFFSET = timedelta(hours=16)
_INT4 = 2 ** 31


def canonical_mbid(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _text(value) -> bool:
    if not isinstance(value, str) or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _cell_ok(table: str, column: str, value) -> bool:
    if value is None:
        # What a clash is judged by has an MBID in every dump
        return column != "gid" or table not in _CLASHING
    if column == "gid":
        return canonical_mbid(value)
    if column in _TEXT_COLUMNS:
        return _text(value)
    if column in _TIME_COLUMNS:
        try:
            offset = datetime.fromisoformat(value).utcoffset()
            wire.peer_time(value if offset is not None else f"{value}+00:00")
        except (TypeError, ValueError):
            return False
        # Python takes offsets up to a day; PostgreSQL refuses one past 15:59.
        return offset is None or abs(offset) < _MAX_UTC_OFFSET
    if column in _BOOL_COLUMNS:
        return isinstance(value, bool)
    bound = 2 ** 15 if column in _SMALLINT_COLUMNS or (table, column) in _SMALLINT_COLUMNS else 2 ** 31
    return isinstance(value, int) and not isinstance(value, bool) and -bound <= value < bound


def _core_ok(core: dict) -> bool:
    """The core fields the import and the check read, of their kind: the
    names matched, each to a list of artist ids; the tables the build cut —
    only those it caps (TABLE_ROW_LIMITS); the dump version."""
    matched = core.get("artists_matched")
    if not isinstance(matched, dict) or not all(
            isinstance(name, str) and isinstance(ids, list)
            and all(isinstance(i, int) and not isinstance(i, bool) and -_INT4 <= i < _INT4 for i in ids)
            for name, ids in matched.items()):
        return False
    truncated = core.get("truncated")
    if truncated is not None and not (isinstance(truncated, list)
                                      and all(isinstance(t, str) and t in TABLE_ROW_LIMITS
                                              for t in truncated)):
        return False
    version = core.get("dump_version")
    return version is None or isinstance(version, str)


def _rows(core: dict):
    """{table: decoded rows} of a verified slice in its wire shape — the core
    fields of their kind (_core_ok), each table one of SLICE_TABLES, each row
    a list of its columns, each cell of its column's kind — or None for
    anything else: a malformed entry is dropped, never raised on, and nothing
    of it reaches a set, a sort or a cast that would raise."""
    if not _core_ok(core):
        return None
    tables = core.get("tables")
    if not isinstance(tables, dict) or not set(tables) <= set(SLICE_TABLES):
        return None
    out = {}
    for t, cols in SLICE_TABLES.items():
        raw = tables.get(t) or []
        if not isinstance(raw, list) or not all(isinstance(r, str) for r in raw):
            return None
        try:
            rows = [wire.loads(r) for r in raw]
        except ValueError:
            return None
        if not all(isinstance(r, list) and len(r) == len(cols)
                   and all(_cell_ok(t, c, v) for c, v in zip(cols, r)) for r in rows):
            return None
        out[t] = rows
    return out


def carried(rows: Dict[str, list]) -> List[str]:
    """The MBIDs of a slice's artist, group, release and recording rows — what
    a clash MusicBrainz settles can find the kept blobs that carry by."""
    out = set()
    for t in _CLASHING:
        g = SLICE_TABLES[t].index("gid")
        out.update(r[g] for r in rows.get(t) or [] if r[g])
    return sorted(out)


def _as_the_loader_keeps(tables: dict) -> dict:
    """A slice's filtered subtrees cut as the dump loader keeps them
    (mb_dump_load._ROW_FILTERS): the url subtree to Bandcamp shop pages
    (mb_slice_queries.bandcamp_page) — the Buy button opens what these rows
    name, and a slice is the author's word, not a store's — and the voice
    subtree to the vocal and member-of-band links, the rows mb_artist_voice
    reads."""
    urls = [r for r in tables.get("mb_url") or [] if bandcamp_page(r[_URL_COL])]
    kept = {r[_URL_ID_COL] for r in urls}
    out = dict(tables, mb_url=urls)
    for t in ("mb_l_artist_url", "mb_l_release_url"):
        out[t] = [r for r in tables.get(t) or [] if r[_LINK_URL_COL] in kept]
    links = [r for r in tables.get("mb_link") or [] if r[_LINK_TYPE_COL] in VOICE_LINK_TYPES]
    voiced = {r[_LINK_ID_COL] for r in links}
    out["mb_link"] = links
    out["mb_link_attribute"] = [r for r in tables.get("mb_link_attribute") or []
                                if r[_ATTRIBUTE_LINK_COL] in voiced]
    for t in ("mb_l_artist_artist", "mb_l_artist_recording"):
        out[t] = [r for r in tables.get(t) or [] if r[_REL_LINK_COL] in voiced]
    return out


Clash = Tuple[str, str, str, Optional[str], Optional[str]]


def clashes(conn, tables: Dict[str, list]) -> List[Clash]:
    """(table, the MBID a row of `tables` carries, the MBID held, the two
    rows' names) for every artist, group, release or recording row whose id
    is held here under another MBID — names None — and every artist or group
    row whose MBID is held here under another id — the MBID twice, the names
    for MusicBrainz's answer to tell apart (_CLASHING). An honest dump never
    yields one: MusicBrainz never reuses an id, and one MBID has one row."""
    out: List[Clash] = []
    with conn.cursor() as cur:
        for t in _CLASHING:
            rows = tables.get(t) or []
            if not rows:
                continue
            cols = SLICE_TABLES[t]
            i, g = cols.index("id"), cols.index("gid")
            incoming = {r[i]: r[g] for r in rows if r[g]}
            if not incoming:
                continue
            cur.execute(f"SELECT id, gid::text FROM {t} WHERE id = ANY(%s)", (list(incoming),))
            for rid, held in cur.fetchall():
                if held and held != incoming[rid]:
                    out.append((t, incoming[rid], held, None, None))
            if t not in _NAMED:
                continue
            n = cols.index("name")
            by_gid = {r[g]: (r[i], r[n]) for r in rows if r[g]}
            cur.execute(f"SELECT gid::text, id, name FROM {t} WHERE gid = ANY(%s::uuid[])",
                        (list(by_gid),))
            for gid, held_id, held_name in cur.fetchall():
                if by_gid[gid][0] != held_id:
                    out.append((t, gid, gid, by_gid[gid][1], held_name))
    return out


def insert_rows(conn, nk: str, tables: Dict[str, list]) -> Tuple[int, int, List[Clash]]:
    """A slice's rows into the mb_* tables — none of them when one clashes
    (`clashes`): a clashing row's neighbours would otherwise attach to the
    entity held under that id. Returns (received, inserted, clashes). Rows
    travel as canonical JSON inside the signed blob, decoded and checked by
    the caller; identifiers never come from the wire: only SLICE_TABLES
    names and columns build SQL."""
    found = clashes(conn, tables)
    received = sum(len(r) for r in tables.values())
    if found:
        return received, 0, found
    inserted = 0
    with conn.cursor() as cur:
        attributes = tables.get("mb_link_attribute") or []
        if attributes:
            # MusicBrainz shares one link row among every relation of its
            # type, dates and attributes, and never changes its attributes: a
            # link held here keeps the set it came with. Another author's
            # extra attribute on the common plain-vocal link would turn every
            # credit on it background, node-wide.
            cur.execute("SELECT id FROM mb_link WHERE id = ANY(%s)",
                        (sorted({r[_ATTRIBUTE_LINK_COL] for r in attributes}),))
            held = {r[0] for r in cur.fetchall()}
            tables = dict(tables, mb_link_attribute=[r for r in attributes
                                                     if r[_ATTRIBUTE_LINK_COL] not in held])
        for t, cols in SLICE_TABLES.items():
            rows = tables.get(t) or []
            if not rows:
                continue
            done = psycopg2.extras.execute_values(
                cur, f"INSERT INTO {t} ({', '.join(cols)}) VALUES %s "
                     f"ON CONFLICT DO NOTHING RETURNING 1",
                rows, page_size=1000, fetch=True)
            inserted += len(done)
        artists = tables.get("mb_artist") or []
        if artists:
            # MusicBrainz's word on the type and gender of the artists bound
            # to them, which the binding may have found no row for
            # (apply_mb_artist_facts, LASTFM-LAZY-1)
            g = SLICE_TABLES["mb_artist"].index("gid")
            cur.execute("SELECT apply_mb_artist_facts(ARRAY(SELECT artist_id FROM artist_mbids "
                        "WHERE mbid = ANY(%s::uuid[])))", ([r[g] for r in artists],))
    return received, inserted, []


logger = logging.getLogger(__name__)

# Post-import ANALYZE targets — the tables whose planner stats shift from
# "empty" to "populated" and sit on canon's hot join paths.
_ANALYZE_TABLES = (
    "mb_artist", "mb_artist_alias", "mb_artist_credit", "mb_artist_credit_name",
    "mb_release_group", "mb_release", "mb_medium", "mb_track", "mb_recording",
    "mb_url", "mb_l_artist_url", "mb_l_release_url",
    "mb_link", "mb_link_attribute", "mb_l_artist_artist", "mb_l_artist_recording",
)


class MBSliceClient:
    """Imports MB slices from one peer into the local DB."""

    def __init__(
        self,
        peer_api: BackendAPIClient,
        db_dsn: str,
        source_node: str = "",
        backend_api: Optional[BackendAPIClient] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        for_person: bool = False,
    ):
        """`for_person`: the names are the person's own lookup (Discovery's
        mint, the assistant's resolve) — what they bring serves this node
        alone, whatever else names them."""
        self.peer_api = peer_api
        self.db_dsn = db_dsn
        self.source_node = source_node
        self.for_person = for_person
        self.source_addr = addr_uuid(getattr(peer_api, "base_url", ""))
        self.backend_api = backend_api
        self.progress_cb = progress_cb
        self._conn: Optional[psycopg2.extensions.connection] = None
        self._idconn: Optional[psycopg2.extensions.connection] = None

    def _progress(self, msg: str):
        logger.info(msg)
        if self.progress_cb:
            self.progress_cb(msg)

    def _get_conn(self) -> psycopg2.extensions.connection:
        if self._conn is None or self._conn.closed:
            self._conn = psycopg2.connect(self.db_dsn)
            self._conn.autocommit = False
        return self._conn

    def _get_idconn(self) -> psycopg2.extensions.connection:
        """The autocommit connection the identity and penalty checks of every
        batch share — one for the client's life, not one a batch."""
        if self._idconn is None or self._idconn.closed:
            self._idconn = psycopg2.connect(self.db_dsn)
            self._idconn.autocommit = True
        return self._idconn

    def close(self):
        for attr in ("_conn", "_idconn"):
            conn = getattr(self, attr)
            if conn and not conn.closed:
                conn.close()
            setattr(self, attr, None)

    def _relay(self) -> str:
        """The key the peer's TLS channel proved — who passed the slices on."""
        return (getattr(self.peer_api, "peer_pubkey", None) or self.source_node or "").lower()

    def run(self, names: list[str], avoid: Optional[Dict[str, str]] = None,
            min_version: Optional[str] = None) -> dict:
        """Fetch + import one batch of names (per-name signed blobs).

        Each name verifies INDEPENDENTLY against its ORIGINAL author's
        signature and certificate — the peer asked may be a replica
        re-serving someone else's blobs, and that is the design. Verified
        names are imported and closed (mb_slice_fetches); names the peer does
        not hold come back in `missing` and stay pending for the next
        candidate — only a SIGNED empty slice closes a name as a zero-match.
        `avoid` maps a re-opened name (a zero-match, or an answer a clash or a
        rebuild voided) to the author whose answer closed it: that author's
        answer is no answer for it here, from whichever peer it comes — the
        name stays `missing`. The very blob that lost a clash, served again,
        closes the name like a zero-match (re-asked after a month, of another
        author first) and lands nothing. A dump version
        later than the newest MetaBrainz has published (slice_checks.
        version_bound) is no answer either. `min_version`: the names' answers
        are held and one of this dump or a later is asked for
        (mb_slice_queries.outdated_names) — an older one is no answer, whatever
        the peer took the request for; and a name whose answer may not take
        the held one's place (_held_stays: it is in `declined` or `waiting`
        too), or still leaves out what MusicBrainz lists, is `missing` too and
        asked of the next source.
        Returns per-batch stats; an
        'error' dict means the whole exchange failed — `refused` then carries
        what the peer says this node did."""
        resp = self.peer_api.mb_slice(names, min_version)
        if not resp or "error" in resp or "detail" in resp:
            err = (resp or {}).get("error") or (resp or {}).get("detail") or "no response"
            logger.warning(f"MB slice fetch failed ({self.source_node}): {err}")
            out = {"error": err}
            if err == "slice_refused":
                refused = slice_trust.refusal_of(resp)
                if refused is None:
                    # Not a refusal this node can read: the source is dropped,
                    # and nothing of what it said is recorded.
                    return {"error": "malformed refusal"}
                out["refused"] = refused
            if "retry_after" in (resp or {}):
                # A 429: the peer's per-IP window is full. The caller waits
                # it out and re-asks instead of parking the batch.
                out["retry_after"] = resp["retry_after"]
            return out
        if resp.get("v") != PROTOCOL_VERSION:
            logger.warning(f"MB slice from {self.source_node}: incompatible "
                           f"protocol (no v{PROTOCOL_VERSION}) — rejected")
            return {"error": "incompatible slice protocol"}

        slices = resp.get("slices") or {}
        if not isinstance(slices, dict):
            return {"error": "malformed slice answer"}
        relay = self._relay()
        signed: Dict[str, tuple] = {}
        dropped = 0
        for name in names:
            entry = slices.get(name)
            if not isinstance(entry, dict):
                continue                      # missing at this peer
            out = verify_slice_entry(name, entry)
            rows = _rows(out[0]) if out is not None else None
            if rows is None:
                dropped += 1
                logger.warning(f"MB slice for {name!r}: signature/identity/shape "
                               f"check failed — dropped")
                continue
            signed[name] = (out, entry, rows)
        if dropped and not signed:
            return {"error": "all slices failed verification"}
        verified: Dict[str, tuple] = {}
        penalized: List[str] = []
        passed: List[str] = []   # no answer here: asked of the next source
        if signed:
            from desktop.p2p import slice_checks, slice_rebuild
            idconn = self._get_idconn()
            if slice_checks.source_refused(idconn, relay):
                return {"error": "source carries a penalty"}
            bound = slice_checks.version_bound(idconn, "mb")
            # Who brought a proof, for its verifier: only the key the channel
            # proved — the source list's claim could name the author itself.
            proved = (getattr(self.peer_api, "peer_pubkey", None) or "").lower()
            for name, ((core, blob_gz, cert, proof), entry, rows) in signed.items():
                author = entry["author_pubkey"].lower()
                if not slice_checks.version_ok(core.get("dump_version"), bound):
                    # No dump MetaBrainz has published (or not yet, as this
                    # node read its listing): nothing an honest node holds.
                    passed.append(name)
                    logger.warning("MB slice for %r: dump version %r past the newest "
                                   "published — not taken", name[:64],
                                   str(core.get("dump_version"))[:32])
                    continue
                if (avoid and avoid.get(name) == author
                        or min_version is not None and core["dump_version"] < min_version):
                    passed.append(name)
                    continue
                if slice_trust.refused_author(idconn, cert) \
                        or slice_trust.observe_author(idconn, cert, proof, proved) \
                        in (None, "failed"):
                    dropped += 1
                    continue
                if not slice_trust.subtree_ok(core, rows):
                    # Rows the protocol's own walk does not reach: put there by
                    # the author, and passed on by a peer whose check would have
                    # seen it. The conviction and the drop commit together.
                    dropped += 1
                    with slice_rebuild.verdict(idconn):
                        found = slice_trust.proven(
                            idconn, "mb", lower_key(name), author, relay or author, "P2",
                            "subtree", None, core.get("dump_version") or "",
                            hashlib.sha256(blob_gz).hexdigest())
                        if found:
                            slice_rebuild.drop(idconn, found)
                    penalized += found
                    continue
                verified[name] = (core, blob_gz, entry, _as_the_loader_keeps(rows), rows)
            if penalized:
                # What the answer brought before the conviction counts no more
                # than what came after it: nothing of a source quarantined
                # meanwhile, nothing of an author convicted meanwhile.
                if relay and relay in penalized:
                    return {"error": "source carries a penalty"}
                verified = {n: v for n, v in verified.items()
                            if v[2]["author_pubkey"].lower() not in penalized}
        if dropped and not verified and not passed:
            return {"error": "all slices failed verification"}

        stats = {"names": len(names), "matched": 0, "rows_received": 0,
                 "rows_inserted": 0, "truncated": [], "contested": 0,
                 # Every name without an answer here, whatever the reason: the
                 # next source is asked for it.
                 "missing": [n for n in names if n not in verified],
                 # Of these, the ones whose answer may not take the held one's
                 # place (its dump, by name), and the ones it might once
                 # MusicBrainz has answered.
                 "declined": {}, "waiting": []}

        conn = self._get_conn()
        with conn.cursor() as cur:
            # Serialize against a concurrent full dump load (its TRUNCATE+COPY
            # holds the same lock exclusive). Shared: canon runs reading mb_*
            # meanwhile are no conflict — this batch lands in one transaction.
            # Session-scoped, released in finally. A person does not wait a
            # load out.
            cur.execute("SELECT pg_try_advisory_lock_shared(%s)" if self.for_person
                        else "SELECT pg_advisory_lock_shared(%s)", (MB_LOAD_LOCK_KEY,))
            locked = not self.for_person or cur.fetchone()[0]
        if not locked:
            conn.rollback()
            return {"error": "the MusicBrainz tables are being loaded"}
        try:
            from desktop.p2p import slice_checks
            from desktop.p2p.mb_slice_queries import dump_held
            # A dump node's catalogue is its own load: rows another author
            # signed landing in it would go out later in its own builds.
            if dump_held(conn):
                return {"error": "this node holds the dump"}
            # A verdict that committed while this answer was verified or the
            # lock awaited (a rebuild that ran meanwhile has already cleaned
            # up): nothing of a source or an author penalized since lands.
            if slice_checks.source_refused(conn, relay):
                return {"error": "source carries a penalty"}
            penalized_now = slice_trust.penalized_keys(conn)
            brought = []                    # the names that say something new here
            for name, (core, blob_gz, entry, tables, full) in verified.items():
                if entry["author_pubkey"].lower() in penalized_now:
                    stats["missing"].append(name)
                    continue
                with conn.cursor() as cur:
                    cur.execute("SAVEPOINT slice_name")
                try:
                    held = _held(conn, lower_key(name))
                    listed = (listed_unheld(conn, lower_key(name), core["dump_version"])
                              if min_version is not None else set())
                    new_rows = self._import_one(conn, name, held, core, blob_gz, entry, tables, full, relay, stats)
                    if listed and name not in stats["missing"] and listed - _tracklists(full).keys():
                        # A listed group it leaves out, or names without
                        # tracks: the next source may have it.
                        stats["missing"].append(name)
                except psycopg2.Error:
                    # One name's rows the database refuses lose that name
                    # alone; it stays pending for another source.
                    with conn.cursor() as cur:
                        cur.execute("ROLLBACK TO SAVEPOINT slice_name")
                    logger.warning("MB slice for %r could not be imported — that name alone is "
                                   "left out", name[:64], exc_info=True)
                    stats["missing"].append(name)
                    continue
                with conn.cursor() as cur:
                    cur.execute("RELEASE SAVEPOINT slice_name")
                if new_rows:
                    brought.append(lower_key(name))
            if brought:
                _wake_naming(conn, brought)
                _wake_shelves(conn, brought)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock_shared(%s)", (MB_LOAD_LOCK_KEY,))
            conn.commit()

        if stats["truncated"]:
            logger.warning(f"MB slice truncated tables {stats['truncated']} "
                           f"for batch starting {names[0]!r} — canon coverage "
                           f"for oversized artists will be partial")
        self._progress(f"MB slice: {stats['names']} names, "
                       f"{stats['matched']} matches, "
                       f"+{stats['rows_inserted']} rows"
                       + (f", {len(stats['missing'])} missing here"
                          if stats["missing"] else ""))
        return stats

    def _import_one(self, conn, name: str, held: Optional["_Held"], core: dict, blob_gz: bytes, entry: dict,
                    tables: Dict[str, list], full: Dict[str, list], relay: str, stats: dict) -> bool:
        """One verified name into the catalogue, its ledger row, the subject
        index and the replica inventory, in the caller's transaction. An
        answer that may not take the held one's place (_held_stays) lands
        nothing and leaves the name `missing` here. Returns
        whether a reader of this name has something new: rows this node had
        not, or the name's first matching answer — another spelling of it
        ("Simon and Garfunkel") may have brought the rows, and woke its own
        readers alone."""
        from desktop.p2p import slice_checks
        author = entry["author_pubkey"].lower()
        payload = hashlib.sha256(blob_gz).hexdigest()
        nk = lower_key(name)
        if _lost_again(conn, nk, payload):
            # The very blob that lost a clash here: the name's answer is no
            # better than none — closed like a zero-match, re-asked in a month
            # of another author first.
            self._ledger(conn, name, core, author, entry, payload, relay, matched=0)
            slice_checks.apply_subjects(conn, [nk])
            return False
        renews = held is not None and payload != held.payload
        won: List[Clash] = []
        stays = renews and _held_stays(conn, nk, held, core, full, tables, blob_gz, author, relay or author, won)
        if stays:
            why, waits = stays
            stats["missing"].append(name)
            if waits:
                stats["waiting"].append(name)
            else:
                stats["declined"][name] = core["dump_version"]
            logger.warning("MB slice for %r (dump %s, author %s…) %s — the held one stays",
                           name[:64], core["dump_version"], author[:16], why)
            return False
        matched = core.get("artists_matched") or {}
        n_matched = sum(len(v) for v in matched.values())
        stats["matched"] += n_matched
        for t in core.get("truncated") or []:
            if t not in stats["truncated"]:
                stats["truncated"].append(t)
        received, inserted, clashed = insert_rows(conn, nk, tables)
        stats["rows_received"] += received
        stats["rows_inserted"] += inserted
        if not clashed and n_matched and not _matched_landed(conn, core, full):
            # A matched artist that is not here under its own (id, MBID) after
            # the import: the name's answer shows nothing a reader can see, so
            # it closes nothing for good — re-asked in a month, of another
            # author first.
            n_matched = 0
        unanswered = self._ledger(conn, name, core, author, entry, payload, relay, matched=n_matched)
        artists, groups = slice_trust.subjects(core, full)
        slice_trust.index(conn, "mb", nk, author, relay or author, self.source_addr,
                          payload, core.get("dump_version") or "", artists, groups)
        # A group's voice is held once its MBID is the subject of an answer
        # in the ledger (mb_artist_voice): only now, after both rows, does
        # the apply insert_rows made see it — over every subject the name
        # has had, since one an earlier payload named alone loses its answer.
        # A clashed answer landed no rows (its blob is stored contested
        # below; reopen or the ledger's close applies).
        if not clashed:
            slice_checks.apply_subjects(conn, [nk])
        # Replica inventory: keep the verified blob verbatim so this node can
        # re-serve it with the author's signature once it has checked it —
        # unless it came for the imported history or the person's own lookup
        # (the origin it has now, at its fetch). A blob too large to keep
        # removes the name's older one — dump nodes serve those from their
        # own cache.
        kept = store_slice_blob(conn, nk, core.get("dump_version") or "", author,
                                entry["sig"], blob_gz, cap=True, relay=relay or author,
                                contested=bool(clashed), mbids=carried(full),
                                local=self.for_person or local_only(conn, nk))
        if clashed and held:
            stats["contested"] += 1
            if renews:
                # MusicBrainz said each is right (_held_stays): the rows it
                # lands on go, and a rebuild lands it
                slice_checks.land_won(conn, nk, won)
        elif clashed:
            stats["contested"] += 1
            logger.warning("MB slice for %r: %d row(s) clash with rows held here — none "
                           "imported until MusicBrainz settles them", name[:64], len(clashed))
            if kept:
                _note_clashes(conn, nk, payload, clashed, author)
            else:
                # Nothing landed and nothing is kept to settle: the name is not
                # closed for good — re-asked in a month, of another author first.
                self._ledger(conn, name, core, author, entry, payload, relay, matched=0)
                slice_checks.apply_subjects(conn, [nk])
        return inserted > 0 or (unanswered and n_matched > 0 and not clashed)

    def _ledger(self, conn, name: str, core: dict, author: str, entry: dict, payload: str,
                relay: str, matched: int) -> bool:
        """The name's row; returns whether it had no matching answer before."""
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO mb_slice_fetches
                    (name_key, source_node, dump_version, matched_ids,
                     source_pubkey, receipt, payload_sha256,
                     source_addr, relay)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (name_key) DO UPDATE SET
                    source_node = EXCLUDED.source_node,
                    dump_version = EXCLUDED.dump_version,
                    matched_ids = EXCLUDED.matched_ids,
                    source_pubkey = EXCLUDED.source_pubkey,
                    receipt = EXCLUDED.receipt,
                    payload_sha256 = EXCLUDED.payload_sha256,
                    source_addr = EXCLUDED.source_addr,
                    relay = EXCLUDED.relay,
                    void = FALSE,
                    fetched_at = now()
                RETURNING old.void OR coalesce(old.matched_ids, 0) = 0
            """, (lower_key(name), self.source_node or author,
                  core.get("dump_version"), matched,
                  author, entry["sig"], payload,
                  self.source_addr, relay or author))
            return cur.fetchone()[0]

    def finalize(self):
        """After the last batch of a run: refresh planner stats and hand the
        freshly-imported facts to the backend canon pipeline."""
        conn = self._get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("ANALYZE " + ", ".join(_ANALYZE_TABLES))
            conn.commit()
        finally:
            self.close()
        if self.backend_api:
            result = self.backend_api.canonicalize()
            if not result or not (result.get("started") or result.get("running")):
                logger.warning(f"backend canonicalize trigger failed: {result}")


# The owned artists whose files' tags name a name a slice just answered, as
# their whole artist or a part of it, or as a guest of a title ("(feat. X)":
# MusicBrainz's names alone are credited, credits.derive_featured): a file's
# identity and its guests read MusicBrainz's rows by that name (canon.occurrence.file_identity — a compound's parts, a
# name registered whole, a spelling, a bound recording's credit), so the
# canon's pass of the artist its track is on, which ends by putting every
# file of its copies where its identity says, is due again. So is an owned
# artist who bears the name: a file may be on him by a similar name and its
# album alone, until his own slice says what he recorded ("Stone Garden" on
# "Stone Gardens": canon.occurrence._ArtistReading._holds_any). The names of the
# owner's imported history that no artist was found for are read by the same
# rule (canon.scrobbles._Credits) and are due again too. A name matched
# as a word, not a substring ("Air" wakes no "Fair"), accents and punctuation
# aside on both sides, as the reading looks it up: the name asked is often
# MusicBrainz's ("Sinéad O’Connor"), the tag's "U2 & Sinéad O'Connor". The
# names' rows are taken in the names' order, as the resolver takes them
# (canon.scrobbles._lock_names): neither waits on the other in a ring.
_FOLDED = "f_unaccent(translate(normalize({}), '`´', ''''''))"
_WAKE_FILES_NAMING = f"""
    UPDATE artists a SET last_mb_sync = NULL
     WHERE a.last_mb_sync IS NOT NULL AND a.id IN (
           SELECT ta.artist_id
             FROM (SELECT track_id, raw_artist, raw_album_artist, raw_track_name FROM media_files
                   UNION ALL
                   SELECT track_id, raw_artist, raw_album_artist, raw_track_name FROM hqp_library_files) f
             JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
            WHERE {_FOLDED.format("coalesce(nullif(f.raw_artist, ''), f.raw_album_artist)")} ~ %(word)s
               OR f.raw_track_name ~* '[([]\\s*(feat|ft|featuring)\\M'
                  AND {_FOLDED.format("f.raw_track_name")} ~ %(word)s
           UNION
           SELECT ta.artist_id FROM artists o
             JOIN track_artists ta ON ta.artist_id = o.id AND ta.role = 'primary'
             JOIN owned_files f ON f.track_id = ta.track_id
            WHERE lower(btrim(o.name)) = ANY(%(names)s))"""
_WAKE_SCROBBLES_NAMING = f"""
    WITH naming AS MATERIALIZED (
        SELECT n.name_key FROM pending_scrobble_artists n
         WHERE n.artist_id IS NULL AND {_FOLDED.format("n.name_key")} ~ %(word)s
         ORDER BY n.name_key FOR NO KEY UPDATE)
    UPDATE pending_scrobble_artists n SET touched_at = clock_timestamp()
      FROM naming WHERE n.name_key = naming.name_key"""


def _wake_naming(conn, name_keys: list[str]) -> None:
    """One pass for the names a batch brought: each reads every file's tags,
    and no index serves it."""
    with conn.cursor() as cur:
        cur.execute(f"SELECT {_FOLDED.format('n')} FROM unnest(%s::text[]) AS n", (name_keys,))
        # A run of spaces is one space to the reading: the pattern allows for
        # it, so no file's tag is rewritten to be compared
        named = "|".join(sorted({r"\s+".join(map(re.escape, r[0].split())) for r in cur.fetchall()}))
        word = f"(^|[^[:alnum:]])({named})($|[^[:alnum:]])"
        cur.execute(_WAKE_FILES_NAMING, {"word": word, "names": name_keys})
        cur.execute(_WAKE_SCROBBLES_NAMING, {"word": word})


def _wake_shelves(conn, name_keys: list[str]) -> None:
    """The artists of the names a batch brought: what is missing of theirs is
    derived again (backend/discography.py), not a month after the last time."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE artists SET last_album_sync = NULL
                        WHERE last_album_sync IS NOT NULL AND lower(btrim(name)) = ANY(%s)""", (name_keys,))


# What MusicBrainz says of each artist and group of the held answer that an
# answer lacks: 'gone' — it merged or removed it, or the name is not (or no
# more) that artist's —, 'stands' — it has it, and so the answer should —, or
# 'open' — not asked, or asked too long ago to say so. An artist's own list says
# it of every group of his at once — that one is gone, only when it was read
# since the held dump: of the held artists credited on a group (of all of them,
# while its rows here credit none), one whose list has it is enough. The artist
# this node binds the name to stands under any name. The last column is what to
# ask: a list is not read again within the month, and what it lacks may be newer
# than it, so then the group itself is asked about. No group of MusicBrainz's
# credits twenty artists of one name.
_LOST = """
    WITH a AS (
        SELECT m.mbid, m.mbid <> ALL(%(artists)s::uuid[]) AS lost, b.bound,
               CASE WHEN w.status <> 'found' THEN 'gone'
                    WHEN w.answered_at > now() - %(fresh)s THEN
                         CASE WHEN b.bound OR n.named THEN 'stands' ELSE 'gone' END
                    ELSE 'open' END AS word
          FROM unnest(%(held_artists)s::uuid[]) AS m(mbid)
          LEFT JOIN mbws_answers w ON w.kind = 'artist' AND w.mbid = m.mbid
         CROSS JOIN LATERAL (SELECT EXISTS (
                   SELECT 1 FROM artist_mbids am JOIN artists h ON h.id = am.artist_id
                    WHERE am.mbid = m.mbid AND lower(btrim(h.name)) = %(nk)s) AS bound) b
         CROSS JOIN LATERAL (SELECT EXISTS (
                   SELECT 1 FROM (SELECT x.name FROM mbws_artists x WHERE x.mbid = m.mbid
                                   UNION ALL
                                  SELECT x.name FROM mbws_artist_aliases x WHERE x.artist = m.mbid) his
                     JOIN unnest(%(names)s::text[]) AS v(name)
                       ON lower(his.name) = lower(v.name) OR f_unaccent(his.name) = f_unaccent(v.name)) AS named) n),
    credited AS MATERIALIZED (
        SELECT artist_credit, artist FROM (
            SELECT k.artist_credit, ma.gid AS artist, row_number() OVER (PARTITION BY k.artist_credit) AS n
              FROM (SELECT DISTINCT r.artist_credit FROM mb_release_group r WHERE r.gid = ANY(%(groups)s::uuid[])) k
              JOIN mb_artist_credit_name cn ON cn.artist_credit = k.artist_credit
              JOIN mb_artist ma ON ma.id = cn.artist
             WHERE ma.gid = ANY(%(held_artists)s::uuid[])) x WHERE n <= 20),
    g AS (
        SELECT v.mbid,
               CASE WHEN l.since AND NOT l.has THEN 'gone'
                    WHEN a.lost THEN a.word
                    WHEN l.fresh AND l.has OR w.answered_at > now() - %(fresh)s THEN 'stands'
                    ELSE 'open' END AS word,
               CASE WHEN a.lost THEN 'artist ' || a.mbid
                    WHEN l.fresh THEN 'release_group ' || v.mbid
                    ELSE 'artist_release_groups ' || a.mbid END AS ask
          FROM unnest(%(groups)s::uuid[]) AS v(mbid)
          LEFT JOIN mb_release_group r ON r.gid = v.mbid
          LEFT JOIN credited c ON c.artist_credit = r.artist_credit
          JOIN a ON a.mbid = coalesce(c.artist, a.mbid)
          LEFT JOIN LATERAL (
               SELECT x.answered_at > now() - %(fresh)s AS fresh,
                      to_char(x.answered_at AT TIME ZONE 'UTC', 'YYYYMMDD-HH24MISS') > %(held)s AS since,
                      EXISTS (SELECT 1 FROM mbws_artist_release_groups y
                               WHERE y.artist = x.target AND y.release_group = v.mbid) AS has
                 FROM mbws_answers x WHERE x.kind = 'artist_release_groups' AND x.mbid = a.mbid) l ON TRUE
          LEFT JOIN mbws_answers w ON w.kind = 'release_group' AND w.mbid = v.mbid
         WHERE w.status IS NULL OR w.status = 'found')
    SELECT 'artist', a.bound, a.word, ARRAY['artist ' || a.mbid] FROM a WHERE a.lost AND a.word <> 'gone'
     UNION ALL
    SELECT 'release_group', EXISTS (SELECT 1 FROM albums al WHERE al.musicbrainz_id = g.mbid),
           CASE WHEN bool_or(g.word = 'stands') THEN 'stands' ELSE 'open' END,
           array_agg(DISTINCT g.ask) FILTER (WHERE g.word = 'open')
      FROM g GROUP BY g.mbid HAVING bool_or(g.word <> 'gone')"""
# The questions one answer that lacks something may ask at once, and the
# releases asked about for one that carries few of the held recordings.
_ASKED = 10
_RELEASES_ASKED = 3


class _Held(NamedTuple):
    """The answer in force for a name; its blob, when it is kept."""
    author: str
    payload: str
    version: str
    artists: List[str]
    groups: List[str]
    blob: Optional[bytes]
    since: str


def _held(conn, nk: str) -> Optional[_Held]:
    with conn.cursor() as cur:
        cur.execute("""SELECT lower(btrim(f.source_pubkey)), btrim(f.payload_sha256), i.dump_version, i.subject_artists::text[],
                              i.subject_groups::text[], b.blob_gz, f.fetched_at::text
                         FROM mb_slice_fetches f
                         JOIN slice_index i ON i.family = 'mb' AND i.key = f.name_key
                                           AND i.payload_sha256 = f.payload_sha256
                         LEFT JOIN mb_slice_blobs b ON b.name_key = f.name_key
                              AND coalesce(b.payload_sha256, encode(sha256(b.blob_gz), 'hex')) = f.payload_sha256
                        WHERE f.name_key = %s AND NOT f.void AND f.matched_ids > 0
                        ORDER BY i.id DESC LIMIT 1""", (nk,))
        row = cur.fetchone()
    return _Held(*row) if row else None


def _held_stays(conn, nk: str, held: _Held, core: dict, rows: Dict[str, list], tables: Dict[str, list],
                blob_gz: bytes, author: str, relay: str, won: List[Clash]) -> Optional[Tuple[str, bool]]:
    """(why, in words for the log; whether MusicBrainz is asked something the
    answer waits for) when the held answer keeps its place against this one,
    None when this one takes it — `won`: the clashes MusicBrainz gave it. What
    this node reads, keeps and passes on is not given up for less, whoever
    signed it, and neither is it kept against MusicBrainz's word: a later dump
    holds what an earlier one did but for what MusicBrainz merged, removed or
    renamed (_lacks), and the rows of the two clash only where one is false
    (_clashing). An older answer never takes the place. MusicBrainz is asked
    about a few answers of one author's (slice_trust.asked_about); the next is
    taken for what its answers here say of it."""
    from desktop.p2p import slice_checks
    if core["dump_version"] < held.version:
        return f"is older than the held one of {held.version}", False
    word = _lacks(conn, nk, held, core, rows) or _clashing(conn, held, tables, blob_gz, won)
    if word is None:
        if won and not slice_checks.win_allowed(conn, author):
            return "clashes with rows held here: no more rebuilds for its author today", True
        return None
    why, need = word
    if not need:
        return why, False
    # What it says, not how it was packed: gzip writes the time into a blob
    if not slice_trust.asked_about(conn, nk, author, relay, core["dump_version"],
                                   hashlib.sha256(gzip.decompress(blob_gz)).hexdigest()):
        return f"{why}: enough was asked about its author's answers this month", False
    mb_asks.enqueue(conn, need, slice_checks.PRIORITY, author=author)
    return f"{why}: MusicBrainz is asked", True


def _drawn(held: _Held, items: Iterable) -> list:
    """`items` in an order no author can foresee — what is judged first is not
    his to choose —, the same one at every run while the held answer stays."""
    return sorted(items, key=lambda x: hashlib.sha256(f"{held.since}{x}".encode()).digest())


def _clashing(conn, held: _Held, tables: Dict[str, list], blob_gz: bytes,
              won: List[Clash]) -> Optional[Tuple[str, list]]:
    """(why, the questions that tell) while an answer's clashes with the rows
    here do not let it take the held one's place, None once they do — won, each
    of them, into `won`. Each is judged by itself but, after the first
    CLASHES_ASKED, one whose held row stays with no answer: every kept blob
    that carries it has lost to one of these — what carries a false row loses
    whole — or none does, and it goes with the rebuild a win asks for. An
    answer in force too large to be kept (slice_checks.of_unkept) loses
    nothing unjudged: a false row in the place of one of its own would keep
    it out when it comes again."""
    from desktop.p2p import slice_checks
    found = _drawn(held, clashes(conn, tables))
    if not found:
        return None
    why = "clashes with rows held here"
    if len(blob_gz) > RESERVE_BLOB_MAX_GZ:
        return f"{why}, too large to be kept for a rebuild", []
    need: list = []
    lose: Set[str] = set()
    waiting = 0
    carriers, unkept = {}, set()
    if len(found) > CLASHES_ASKED:
        rows = {c[2] for c in found}
        carriers, unkept = slice_checks.carriers(conn, rows), slice_checks.of_unkept(conn, rows)
    for n, clash in enumerate(found):
        if n >= CLASHES_ASKED and clash[2] not in unkept and carriers.get(clash[2], set()) <= lose:
            continue
        word = slice_checks.clash_verdict(conn, clash, need)
        if word == "lost":
            return why, []
        if word == "won":
            won.append(clash)
            lose |= carriers.get(clash[2], set())
            continue
        waiting += 1
        if waiting == (CLASHES_ASKED if len(won) < CLASHES_ASKED else _CLASHES_AT_ONCE):
            break
    return (why, need) if need else None


def _lacks(conn, nk: str, held: _Held, core: dict, rows: Dict[str, list]) -> Optional[Tuple[str, list]]:
    """(what a later answer lacks of the held one, the questions that tell
    whether MusicBrainz has it still — none, when it says so): the artist this
    node binds the name to or a group it has an album of; every artist; more
    than one in twenty of the held groups (one, of a few); or more than half of
    the recordings of the groups left. A group counts with its tracks, where
    the held blob is kept to say which it had. None when it lacks nothing that
    counts, or MusicBrainz lacks it too."""
    artists, groups = slice_trust.subjects(core, rows)
    here = _tracklists(_rows(wire.loads(gzip.decompress(held.blob))) or {}) if held.blob else {}
    brought = _tracklists(rows)
    gone = {g for g in held.groups if g not in groups or here.get(g) and not brought.get(g)}
    with conn.cursor() as cur:
        cur.execute(_LOST, {"held_artists": held.artists, "artists": artists, "groups": sorted(gone), "nk": nk,
                            "held": held.version, "names": name_spellings(nk), "fresh": mb_asks.FRESH})
        lost = cur.fetchall()

    def too_much(part: list) -> bool:
        return (any(bound for _kind, bound, *_ in part)
                or not artists and any(kind == "artist" for kind, *_ in part)
                or sum(kind == "release_group" for kind, *_ in part) > max(1, len(held.groups) // 20))
    why = f"lacks {len(lost)} of the {len(held.artists) + len(held.groups)} artists and groups held" \
        if artists else "matches nobody"
    if too_much([x for x in lost if x[2] == "stands"]):
        return why, []
    if too_much(lost):
        need = {tuple(q.split(" ")) for *_, asks in lost for q in asks or ()}
        return why, sorted(need)[:_ASKED]
    stay = {(g, release): recordings for g, releases in here.items() if g in held.groups and g not in gone
            for release, recordings in releases.items()}
    had = set().union(*stay.values())
    has = {r for releases in brought.values() for recordings in releases.values() for r in recordings}
    if 2 * len(had - has) <= len(had):
        return None
    why = f"lacks {len(had - has)} of the {len(had)} recordings held"
    need = []
    for group, release in _drawn(held, [k for k, recordings in stay.items() if recordings - has])[:_RELEASES_ASKED]:
        word = mb_asks.answer(conn, "release", release)
        if word is None:
            need.append(("release", release))
        elif word[0] != "unknown":
            # Which recordings a release's tracks are of, and whose it is, is
            # MusicBrainz's to say: that it knows a recording, or the release,
            # says nothing of this place. In another group it counts when it is
            # by an artist this answer names: the held group was merged into
            # that one, or the release moved there.
            left_out = stay[group, release] - has
            with conn.cursor() as cur:
                cur.execute("""SELECT count(DISTINCT t.recording),
                                      r.release_group = %(group)s::uuid OR EXISTS (
                                          SELECT 1 FROM mbws_credits c
                                           WHERE c.owner_kind = 'release' AND c.owner = r.mbid
                                             AND c.artist = ANY(%(artists)s::uuid[]))
                                 FROM mbws_tracks t JOIN mbws_releases r ON r.mbid = t.release
                                WHERE t.release = %(release)s::uuid AND t.recording = ANY(%(left_out)s::uuid[])
                                GROUP BY r.mbid""",
                            {"group": group, "artists": sorted(artists), "release": word[1] or release,
                             "left_out": sorted(left_out)})
                on_it, counts = cur.fetchone() or (0, False)
            if 2 * on_it <= len(left_out) or not counts:
                continue
            return why, []
    return (why, need) if need else None


def _tracklists(rows: Dict[str, list]) -> Dict[str, Dict[str, Set[str]]]:
    """{release group: {release: the recordings its tracks are of}} of a blob's
    rows, by MBID — what has no track is not in it."""
    def pairs(table: str, key: str, value: str):
        k, v = SLICE_TABLES[table].index(key), SLICE_TABLES[table].index(value)
        return ((r[k], r[v]) for r in rows.get(table) or [])
    group, recording = dict(pairs("mb_release_group", "id", "gid")), dict(pairs("mb_recording", "id", "gid"))
    release, medium = dict(pairs("mb_release", "id", "gid")), dict(pairs("mb_medium", "id", "release"))
    group_of = {r: group.get(g) for r, g in pairs("mb_release", "id", "release_group")}
    out: Dict[str, Dict[str, Set[str]]] = {}
    for m, r in pairs("mb_track", "medium", "recording"):
        of = medium.get(m)
        if group_of.get(of) and recording.get(r):
            out.setdefault(group_of[of], {}).setdefault(release[of], set()).add(recording[r])
    return out


def _lost_again(conn, nk: str, payload: str) -> bool:
    """The kept blob of the name with this payload lost a clash here."""
    with conn.cursor() as cur:
        cur.execute("""SELECT 1 FROM mb_slice_blobs
                        WHERE name_key = %s AND suspect AND contested
                          AND coalesce(payload_sha256, encode(sha256(blob_gz), 'hex')) = %s""",
                    (nk, payload))
        return cur.fetchone() is not None


def _matched_landed(conn, core: dict, rows: Dict[str, list]) -> bool:
    """Every artist the blob matched is here under its own (id, MBID)."""
    cols = SLICE_TABLES["mb_artist"]
    i, g = cols.index("id"), cols.index("gid")
    ids = {a for v in (core.get("artists_matched") or {}).values() for a in v}
    pairs = sorted({(r[i], r[g]) for r in rows.get("mb_artist") or [] if r[i] in ids and r[g]})
    if len(pairs) < len(ids):
        return False
    with conn.cursor() as cur:
        cur.execute("""SELECT count(*) FROM mb_artist a
                         JOIN unnest(%s::int[], %s::uuid[]) AS p(id, gid)
                           ON a.id = p.id AND a.gid = p.gid""",
                    ([p[0] for p in pairs], [p[1] for p in pairs]))
        return cur.fetchone()[0] == len(pairs)


def _note_clashes(conn, nk: str, payload: str, clashed: list, author: str) -> None:
    """The clashes of the kept blob `payload`, for its check (desktop/p2p/
    slice_checks.py) to settle on MusicBrainz's answers — against this blob
    alone, never a later one of the name — one at a time, at the check's
    priority. The name is not closed meanwhile: asked again at once, of
    another author first (slice_checks.reopen). A blob with more than
    CLASHES_ASKED clashes loses at once, nothing asked."""
    from desktop.p2p import slice_checks
    if len(clashed) > CLASHES_ASKED:
        slice_checks.lose(conn, nk, payload)
        logger.warning("MB slice for %r: %d clashes — lost without a question", nk[:64],
                       len(clashed))
        return
    with conn.cursor() as cur:
        for table, incoming, held, incoming_name, held_name in clashed:
            cur.execute("""INSERT INTO slice_clashes (family, key, payload_sha256, entity, incoming, held,
                                                      incoming_name, held_name)
                           VALUES ('mb', %s, %s, %s, %s::uuid, %s::uuid, %s, %s) ON CONFLICT DO NOTHING""",
                        (nk, payload, table, incoming, held, incoming_name, held_name))
    slice_checks.reopen(conn, [nk])
    # Only a node that asks MusicBrainz settles a clash; elsewhere the blob
    # stays contested and none of its rows land.
    if mb_asks.node_asks(conn):
        need: list = []
        slice_checks.clash_questions(conn, nk, payload, need)
        if need:
            mb_asks.enqueue(conn, need, slice_checks.PRIORITY, slice_checks.SUBJECT,
                            slice_checks.subject_key("mb", nk), author)
