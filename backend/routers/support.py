"""The support desk — the master's Web-UI-surface API over what user nodes
sent (P2P_NETWORK.md § "Support diagnostics"): a per-node overview, event
reports, warrant issue + dispatch, bundle open / delete. HMAC like
everything on 8800, and 404 unless this node IS the shipped master, so
the routes are inert on every other node. Consumed by
mcp/support_server.py (reading) and mcp/support_act_server.py (acting) —
the maintainer works the desk from Claude Code. An answer here carries a
node's text as stored; the MCP servers mark it as data
(mcp/support_desk.py node_text), so no error detail may embed it unmarked.

A bundle is stored as received (boxed); `open` decrypts it with the
master's own key and unpacks it under SUPPORT_DIR — a bind mount, so the
files are readable from the host. Plaintext leaves the database only on
that explicit call.
"""

import gzip
import io
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from config import settings
from db_pool import db_execute, db_query, db_query_one, get_conn
from desktop.p2p import diag_protocol, wire
from desktop.p2p.master_node import is_master
from p2p_identity import load_signing_key

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/support", tags=["support"])

SUPPORT_DIR = Path(os.getenv("SAUTIUM_SUPPORT_DIR", "/app/data/support"))
REPORT_KEEP_DAYS = 180
BUNDLE_KEEP_DAYS = 30
# How many events the desk keeps of one node, its newest, and of all of them
# together: whoever holds a friend's key may report, so what is kept has a
# bound that no node's writing moves. An event is 4 KB at most
# (diag_protocol.EVENT_DETAIL_MAX_CHARS), so the whole is some 0.4 GB.
REPORTS_PER_NODE = 500
REPORTS_IN_ALL = 100_000
# The desk is swept at the master's start, once a day by the background loop,
# and as soon as this many events came since the last time.
SWEEP_EVERY_S = 86_400
SWEEP_EVERY_EVENTS = 1_000
# The assistants a node runs: a sign-in to any other is no word of ours
AGENTS = ("claude", "codex")
PROBLEM_KINDS = ("service.start_failed", "p2p.start_failed", "backend.crashed",
                 "backend.gave_up", "agent.signin_failed", "agent.signin_timeout",
                 "chat.error", "sync.failed", "sync.import_failed", "update.failed",
                 "migration.waiting", "database.drift")


# The Worker's mail guard as last read (desktop/p2p/mailbox_client.py
# read_guard: at every connect and at the Worker's word), None while it is
# open. Process memory is enough: a start connects, and reads it.
_mail_guard: Optional[Dict[str, Any]] = None


def mail_guard_read(state: Optional[Dict[str, Any]]) -> None:
    global _mail_guard
    before = _mail_guard
    if state == before:
        return
    _mail_guard = state
    try:
        db_execute("NOTIFY sautium_notices")
    except Exception:
        _mail_guard = before        # untold is unread: the next connect reads it again
        raise


def mail_guard_notice() -> Optional[Dict[str, Any]]:
    """The mail guard shut: a report on the maintainer's pages, once a
    shutting, gone when it opens."""
    if _mail_guard is None:
        return None
    return {"key": "mail.guard", "kind": "warning", "domain": "support", "since": _mail_guard.get("since"),
            "until": None, "data": {k: _mail_guard.get(k) for k in ("sent", "back", "days", "opens")}}


def _require_master() -> None:
    if not is_master():
        raise HTTPException(status_code=404, detail="Not found")


_HEX = re.compile(r"[0-9a-f]{1,64}")


def _resolve_node(node: str, *, by_key: bool = False) -> str:
    """A username or a key prefix → the node's pubkey; 404 unknown, 409
    ambiguous. `by_key`: a key prefix of 16 hex at least alone, which no
    username can stand in for — a username is the node's own choice, and
    one shaped as another node's key would block or take its place."""
    node = node.strip()
    if not node:
        raise HTTPException(status_code=400, detail="node is required")
    prefix = node.lower()
    is_key = bool(_HEX.fullmatch(prefix))
    if by_key and not (is_key and len(prefix) >= 16):
        raise HTTPException(status_code=400, detail="name the node by its key, 16 hex at least")
    # A prefix only as hex, so the desk's input holds no LIKE wildcard
    rows = db_query("""
        SELECT pubkey FROM (
            SELECT public_key_hex AS pubkey FROM friends
             WHERE (NOT %(by_key)s AND username = %(n)s)
                OR (%(is_key)s AND public_key_hex LIKE %(p)s)
            UNION
            SELECT node_pubkey FROM support_reports
             WHERE %(is_key)s AND node_pubkey LIKE %(p)s
        ) x LIMIT 2
    """, {"n": node, "p": prefix + "%", "is_key": is_key, "by_key": by_key})
    # The detail never echoes `node`: the desk may have copied it from a
    # node's own name
    if not rows:
        raise HTTPException(status_code=404, detail="no node matches")
    if len(rows) > 1:
        raise HTTPException(status_code=409, detail="more than one node matches — use a longer key prefix")
    return rows[0]["pubkey"]


def _out(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()}


# ---------------------------------------------------------------------------
# Overview + reports
# ---------------------------------------------------------------------------

# `ts` is a node's word: it leaves as every reader can take it (wire.readable_sql)
_NODES_SQL = f"""
WITH nodes AS (
    SELECT node_pubkey FROM support_reports
    UNION
    SELECT node_pubkey FROM support_warrants
),
started AS (
    SELECT DISTINCT ON (node_pubkey) node_pubkey, ts, detail
      FROM support_reports WHERE kind = 'node.started'
     ORDER BY node_pubkey, ts DESC
),
last_report AS (
    SELECT DISTINCT ON (node_pubkey) node_pubkey, ts, kind
      FROM support_reports ORDER BY node_pubkey, ts DESC
),
signins AS (
    SELECT DISTINCT ON (node_pubkey, detail->>'agent')
           node_pubkey, detail->>'agent' AS agent, ts
      FROM support_reports
     WHERE kind = 'agent.signin_opened' AND detail->>'agent' = ANY(%(agents)s)
     ORDER BY node_pubkey, detail->>'agent', ts DESC
),
unresolved AS (
    SELECT s.node_pubkey,
           jsonb_agg(jsonb_build_object('agent', s.agent, 'opened_at', s.ts)
                     ORDER BY s.ts) AS items
      FROM signins s
     WHERE NOT EXISTS (
        SELECT 1 FROM support_reports r
         WHERE r.node_pubkey = s.node_pubkey
           AND r.kind = 'agent.state_changed'
           AND r.detail->>'agent' = s.agent
           AND r.detail->>'to' = 'ready'
           AND r.ts > s.ts)
     GROUP BY s.node_pubkey
),
-- How far a node got in its first steps (diag_events.reached), the earliest
-- of each kind — two machines of one account report under one key. The
-- scan's bit by a jsonb comparison, which no value a node sends can fail
first_run AS (
    SELECT node_pubkey, jsonb_build_object(
               'started_at', min(ts) FILTER (WHERE kind = 'node.started'),
               'folder_added_at', min(ts) FILTER (WHERE kind = 'first_run.folder_added'),
               'scan_done_at', min(ts) FILTER (WHERE kind = 'first_run.scan_done'),
               'scan_found_audio', (array_agg(detail->'found_audio' = 'true'::jsonb ORDER BY ts)
                                    FILTER (WHERE kind = 'first_run.scan_done'))[1],
               'first_play_at', min(ts) FILTER (WHERE kind = 'first_run.first_play')) AS steps
      FROM support_reports
     WHERE kind IN ('node.started', 'first_run.folder_added', 'first_run.scan_done',
                    'first_run.first_play')
     GROUP BY node_pubkey
)
SELECT n.node_pubkey AS pubkey,
       f.username, f.display_name, f.last_seen AS friend_last_seen, f.is_blocked,
       {wire.readable_sql("st.ts")} AS last_started_at, st.detail AS started, fr.steps AS first_run,
       {wire.readable_sql("lr.ts")} AS last_report_at, lr.kind AS last_report_kind,
       COALESCE(u.items, '[]'::jsonb) AS unresolved_signins,
       (SELECT count(*) FROM support_warrants w
         WHERE w.node_pubkey = n.node_pubkey AND w.fulfilled_at IS NULL
           AND w.expires_at > now()) AS open_warrants,
       (SELECT count(*) FROM support_bundles b
         WHERE b.node_pubkey = n.node_pubkey) AS bundles,
       (SELECT count(*) FROM support_reports r
         WHERE r.node_pubkey = n.node_pubkey
           AND r.ts > now() - interval '7 days'
           AND r.kind = ANY(%(problems)s)) AS problems_7d
  FROM nodes n
  LEFT JOIN friends f ON f.public_key_hex = n.node_pubkey
  LEFT JOIN started st ON st.node_pubkey = n.node_pubkey
  LEFT JOIN last_report lr ON lr.node_pubkey = n.node_pubkey
  LEFT JOIN unresolved u ON u.node_pubkey = n.node_pubkey
  LEFT JOIN first_run fr ON fr.node_pubkey = n.node_pubkey
 ORDER BY lr.ts DESC NULLS LAST
"""


def _started_summary(detail: Optional[dict]) -> Optional[dict]:
    """The desk's lines out of a node's start-of-life note. The note is the
    node's word: a part that is not the object this release writes reads as
    none, and closes the list for no other node."""
    if not detail:
        return None

    def part(key: str) -> dict:
        value = detail.get(key)
        return value if isinstance(value, dict) else {}

    return {
        "commit": detail.get("commit"),
        "build": detail.get("build"),
        "app_version": detail.get("app_version"),
        "os": detail.get("os"),
        "language": part("locale").get("effective"),
        "profile": part("hardware").get("profile"),
        "gpu": part("gpu").get("name"),
        "agents": detail.get("agents"),
        "unclean_shutdown": detail.get("unclean_shutdown"),
        "reachability": part("settings").get("p2p.reachability"),
        # A launcher, or a Docker node with or without its host agent: what a
        # bundle can carry. A node a release behind sends none — before
        # 2026-11-21 (B-99) only launchers reported at all.
        "runtime": detail.get("runtime") or {"kind": "launcher"},
    }


@router.get("/nodes")
def support_nodes() -> List[Dict[str, Any]]:
    _require_master()
    rows = db_query(_NODES_SQL, {"problems": list(PROBLEM_KINDS), "agents": list(AGENTS)})
    out = []
    for row in rows:
        row["started"] = _started_summary(row.pop("started"))
        out.append(_out(row))
    return out


@router.get("/reports")
def support_reports(node: str = "", kind: str = "", since: str = "",
                    limit: int = 50) -> List[Dict[str, Any]]:
    _require_master()
    clauses, params = [], {}
    if node:
        clauses.append("node_pubkey = %(node)s")
        params["node"] = _resolve_node(node)
    if kind:
        clauses.append("kind = %(kind)s")
        params["kind"] = kind
    if since:
        try:
            params["since"] = datetime.fromisoformat(since)
        except ValueError:
            raise HTTPException(status_code=400, detail="since must be ISO 8601")
        clauses.append("ts >= %(since)s")
    params["limit"] = max(1, min(int(limit), 500))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db_query(f"""
        SELECT id, node_pubkey, kind, {wire.readable_sql("ts")} AS ts, received_at, detail
          FROM support_reports{where}
         ORDER BY support_reports.ts DESC LIMIT %(limit)s
    """, params)
    return [_out(r) for r in rows]


@router.get("/friend")
def support_friend(node: str = "", key: str = "") -> Dict[str, Any]:
    """The friend row of the one node `node` (a username or a key prefix)
    or `key` (a key prefix alone, for the desk's acting tools) names, over
    every friend and reporter: the desk's chat tools address it by id."""
    _require_master()
    if bool(node) == bool(key):
        raise HTTPException(status_code=400, detail="give node or key")
    pubkey = _resolve_node(key or node, by_key=bool(key))
    row = db_query_one("SELECT id, username FROM friends WHERE public_key_hex = %s", (pubkey,))
    if row is None:
        raise HTTPException(status_code=404, detail="that node is no friend of the master")
    return {"friend_id": row["id"], "pubkey": pubkey, "username": row["username"]}


# ---------------------------------------------------------------------------
# Warrants
# ---------------------------------------------------------------------------

class WarrantRequest(BaseModel):
    node: str = Field(..., max_length=128)
    scopes: List[str] = Field(default_factory=lambda: list(diag_protocol.DEFAULT_SCOPES))
    since: Optional[str] = None            # ISO 8601 — chat/events window
    note: Optional[str] = Field(None, max_length=500)
    expires_hours: int = Field(168, ge=1, le=24 * 30)


@router.post("/warrants")
def issue_warrant(req: WarrantRequest) -> Dict[str, Any]:
    _require_master()
    pubkey = _resolve_node(req.node, by_key=True)
    since = None
    if req.since:
        try:
            since = int(datetime.fromisoformat(req.since).timestamp())
        except ValueError:
            raise HTTPException(status_code=400, detail="since must be ISO 8601")
    try:
        warrant = diag_protocol.sign_warrant(
            load_signing_key(settings).sign, target=pubkey, scopes=req.scopes,
            since=since, ttl_s=req.expires_hours * 3600)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db_execute("""
        INSERT INTO support_warrants (id, node_pubkey, scopes, since, note, issued_at, expires_at)
        VALUES (%s, %s, %s, to_timestamp(%s), %s, to_timestamp(%s), to_timestamp(%s))
    """, (warrant["id"], pubkey, warrant["scopes"], since, req.note,
          warrant["issued_at"], warrant["expires_at"]))
    from routers.peer_diag import dispatch_pending
    dispatched = dispatch_pending(pubkey) > 0
    logger.info("support: warrant %s… for %s… scopes=%s %s", warrant["id"][:8], pubkey[:8],
                ",".join(warrant["scopes"]), "pushed" if dispatched else "parked")
    return {"id": warrant["id"], "node_pubkey": pubkey, "scopes": warrant["scopes"],
            "dispatched": dispatched, "expires_at": warrant["expires_at"]}


@router.get("/warrants")
def support_warrants(node: str = "", open_only: bool = False) -> List[Dict[str, Any]]:
    _require_master()
    clauses, params = [], {}
    if node:
        clauses.append("node_pubkey = %(node)s")
        params["node"] = _resolve_node(node)
    if open_only:
        clauses.append("fulfilled_at IS NULL AND expires_at > now()")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db_query(f"""
        SELECT id::text AS id, node_pubkey, scopes, since, note, issued_at, expires_at,
               dispatched_at, fulfilled_at, bundle_id::text AS bundle_id
          FROM support_warrants{where}
         ORDER BY issued_at DESC LIMIT 200
    """, params)
    return [_out(r) for r in rows]


# ---------------------------------------------------------------------------
# Bundles
# ---------------------------------------------------------------------------

@router.get("/bundles")
def support_bundles(node: str = "") -> List[Dict[str, Any]]:
    _require_master()
    params = {}
    where = ""
    if node:
        where = " WHERE b.node_pubkey = %(node)s"
        params["node"] = _resolve_node(node)
    rows = db_query(f"""
        SELECT b.id::text AS id, b.warrant_id::text AS warrant_id, b.node_pubkey,
               b.received_at, b.size_bytes, b.sha256, b.opened_at, b.extract_path,
               w.scopes, w.note
          FROM support_bundles b
          JOIN support_warrants w ON w.id = b.warrant_id{where}
         ORDER BY b.received_at DESC LIMIT 200
    """, params)
    return [_out(r) for r in rows]


# What one bundle may unpack to. The node caps the boxed archive
# (diag_protocol.BUNDLE_MAX_BYTES) and gzip inside it can hold far more; a
# bundle's own entries are a dozen (desktop/diag_bundle.collect), its text a
# few hundred MiB at the very most.
_BUNDLE_ENTRIES = 256
_BUNDLE_UNPACKED_BYTES = 512 * 1024 * 1024
# The tar stream itself, its headers with it: the entries' bytes, a header and
# padding each
_BUNDLE_STREAM_BYTES = _BUNDLE_UNPACKED_BYTES + 4 * 1024 * 1024
# The headers a bundle's tar holds: diag_bundle.collect writes regular files
# with short names, and a folder is taken too. Every other kind — an extended,
# long-name or sparse header among them — carries data tar reads whole as it
# walks the archive, or moves through the stream by rules of its own
_BUNDLE_TYPES = (tarfile.REGTYPE, tarfile.DIRTYPE)


def _unpack(plain: bytes, dest: Path) -> None:
    """The bundle into `dest` (_unpacked_tar, _safe_extract); one that is no
    tar archive is refused as such."""
    with _unpacked_tar(plain) as stream:
        try:
            with tarfile.open(fileobj=stream, mode="r:") as tar:
                _safe_extract(tar, dest)
        except tarfile.TarError as e:
            # tar's own words may quote a member's name — the node's text,
            # which the desk's answer never carries (SEC-S3)
            logger.warning("support: bundle in %s is no tar archive: %.300r", dest.name, str(e))
            raise HTTPException(status_code=422,
                                detail=f"bundle is no tar archive ({type(e).__name__})") from e


def _unpacked_tar(plain: bytes):
    """The bundle's tar stream, out of its gzip into a temporary file within
    _BUNDLE_STREAM_BYTES, its headers walked (_bounded_headers) — all before
    tar reads a header. A bundle that is no gzip stream is refused as such;
    a disk that cannot take one is the master's own failure, raised as
    itself."""
    out = tempfile.TemporaryFile()
    try:
        total = 0
        with gzip.GzipFile(fileobj=io.BytesIO(plain)) as packed:
            while True:
                try:
                    chunk = packed.read(1024 * 1024)
                except (OSError, EOFError, zlib.error) as e:
                    # gzip's words quote the stream's own first bytes
                    logger.warning("support: a bundle is no gzip stream: %.300r", str(e))
                    raise HTTPException(status_code=422,
                                        detail=f"bundle is no gzip stream ({type(e).__name__})") from e
                if not chunk:
                    break
                total += len(chunk)
                if total > _BUNDLE_STREAM_BYTES:
                    raise HTTPException(status_code=422, detail="bundle unpacks past what a bundle holds")
                out.write(chunk)
        _bounded_headers(out)
    except BaseException:
        out.close()
        raise
    out.seek(0)
    return out


def _bounded_headers(stream) -> None:
    """Walk the tar stream's headers as tar will, to its end — the first
    empty block, or a stream too short for a header: one that reads (its
    checksum holds, its numbers are tar's own), of a kind in _BUNDLE_TYPES,
    a folder carrying no data and a file's data within the stream, and
    _BUNDLE_ENTRIES of them at most. Any other header is refused, before tar
    reads one."""
    end = stream.seek(0, io.SEEK_END)
    stream.seek(0)
    headers = 0
    while len(block := stream.read(tarfile.BLOCKSIZE)) == tarfile.BLOCKSIZE and block.strip(b"\0"):
        headers += 1
        if headers > _BUNDLE_ENTRIES:
            raise HTTPException(status_code=422, detail="bundle holds more entries than a bundle has")
        try:
            readable = tarfile.nti(block[148:156]) in tarfile.calc_chksums(block)
            size = tarfile.nti(block[124:136])
        except tarfile.HeaderError:
            readable = False
        if not readable:
            raise HTTPException(status_code=422, detail="bundle holds a header that does not read")
        kind = block[156:157]
        if kind not in _BUNDLE_TYPES or size < 0 or (kind == tarfile.DIRTYPE and size):
            raise HTTPException(status_code=422, detail="bundle holds an entry of a kind a bundle does not")
        data = (size + tarfile.BLOCKSIZE - 1) // tarfile.BLOCKSIZE * tarfile.BLOCKSIZE
        if stream.tell() + data > end:
            raise HTTPException(status_code=422, detail="bundle entry runs past the archive's end")
        stream.seek(data, io.SEEK_CUR)


def _safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    """Regular files and directories under `dest` only — the archive is a
    friend's, still untrusted input — _BUNDLE_ENTRIES of them and
    _BUNDLE_UNPACKED_BYTES in all at most, judged from their headers before
    a byte is written; then unpacked through the standard library's `data`
    filter: no mode bit beyond plain permissions, no owner from the
    archive."""
    root = dest.resolve()
    members, total = [], 0
    for member in tar:
        if len(members) == _BUNDLE_ENTRIES:
            raise HTTPException(status_code=422, detail="bundle holds more entries than a bundle has")
        target = (dest / member.name).resolve()
        if not (member.isfile() or member.isdir()) or root not in target.parents and target != root:
            # by its place in the archive: its name is the node's text,
            # which the desk's answer never carries (SEC-S3)
            logger.warning("support: bundle in %s: entry %d refused: %.300r",
                           dest.name, len(members) + 1, member.name)
            raise HTTPException(status_code=422, detail=(
                f"bundle entry {len(members) + 1} refused: "
                f"{'outside the bundle' if member.isfile() or member.isdir() else 'not a file or folder'}"))
        total += member.size
        if total > _BUNDLE_UNPACKED_BYTES:
            raise HTTPException(status_code=422, detail="bundle unpacks past what a bundle holds")
        members.append(member)
    try:
        tar.extractall(dest, members=members, filter="data")
    except OSError as e:   # entries whose names collide: a file and a folder of one name
        raise HTTPException(status_code=422, detail="bundle entries do not unpack") from e


@router.post("/bundles/{bundle_id}/open")
def open_bundle(bundle_id: str) -> Dict[str, Any]:
    _require_master()
    row = db_query_one("""
        SELECT id::text AS id, node_pubkey, ciphertext, extract_path
          FROM support_bundles WHERE id = %s
    """, (bundle_id,))
    if row is None:
        raise HTTPException(status_code=404, detail="unknown bundle")
    dest = SUPPORT_DIR / row["node_pubkey"][:16] / row["id"]
    if not (row["extract_path"] and Path(row["extract_path"]).exists()):
        from nacl.exceptions import CryptoError
        try:
            plain = diag_protocol.decrypt_from(
                load_signing_key(settings).private_bytes_raw(), row["node_pubkey"],
                bytes(row["ciphertext"]))
        except CryptoError:
            raise HTTPException(status_code=422, detail="bundle does not decrypt with this node's key")
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        _unpack(plain, dest)
        db_execute("UPDATE support_bundles SET opened_at = now(), extract_path = %s WHERE id = %s",
                   (str(dest), bundle_id))
    manifest_path = dest / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else None
    return {"bundle_id": bundle_id, "node_pubkey": row["node_pubkey"],
            "path": str(dest), "manifest": manifest}


@router.delete("/bundles/{bundle_id}")
def delete_bundle(bundle_id: str) -> Dict[str, Any]:
    _require_master()
    row = db_query_one("SELECT extract_path FROM support_bundles WHERE id = %s", (bundle_id,))
    if row is None:
        raise HTTPException(status_code=404, detail="unknown bundle")
    if row["extract_path"] and Path(row["extract_path"]).exists():
        shutil.rmtree(row["extract_path"])
    db_execute("DELETE FROM support_bundles WHERE id = %s", (bundle_id,))
    return {"deleted": bundle_id}


_sweep_lock = threading.Lock()
_swept_at = time.monotonic()       # the master sweeps at its start (main)
_stored_since = 0

# An event's place in what the desk keeps: what _NODES_SQL reads of a node
# before all (the earliest of each of its first steps' kinds, and its last
# start, which says the version it runs), then every
# node's newest, every node's second newest, and so on. So the bound for all
# together falls on whoever wrote the most, and many keys that each write
# much leave a quiet node its events; the first steps of more nodes than the
# bound holds go by who came first.
_TRIM_SQL = """
    DELETE FROM support_reports WHERE id IN (
        SELECT id FROM (
            SELECT id, turn, row_number() OVER (ORDER BY turn, id) AS place FROM (
                SELECT id, CASE WHEN kind = ANY(%(first)s)
                                 AND row_number() OVER (PARTITION BY node_pubkey, kind ORDER BY ts, id) = 1
                                  OR kind = 'node.started'
                                 AND row_number() OVER (PARTITION BY node_pubkey, kind ORDER BY ts DESC, id DESC) = 1
                                THEN 0
                                ELSE row_number() OVER (PARTITION BY node_pubkey ORDER BY id DESC) END AS turn
                  FROM support_reports
                 WHERE %(node)s IS NULL OR node_pubkey = %(node)s) turns) places
         WHERE turn > %(per_node)s OR place > %(in_all)s)
"""


def trim_reports(cur, node: Optional[str] = None) -> int:
    """What the desk keeps of `node`'s reports, or of everyone's; the events
    dropped."""
    cur.execute(_TRIM_SQL, {"node": node, "per_node": REPORTS_PER_NODE, "in_all": REPORTS_IN_ALL,
                            "first": ["node.started", *diag_protocol.FIRST_RUN_KINDS]})
    return cur.rowcount


def sweep_if_due(stored: int = 0) -> None:
    """The sweep, once a day or once SWEEP_EVERY_EVENTS were stored: called
    with each report stored and by the background loop's daily part."""
    global _swept_at, _stored_since
    if not is_master():
        return
    with _sweep_lock:
        _stored_since += stored
        if _stored_since < SWEEP_EVERY_EVENTS and time.monotonic() - _swept_at < SWEEP_EVERY_S:
            return
        _swept_at, _stored_since = time.monotonic(), 0
    sweep_retention()


def sweep_retention() -> None:
    """Reports past REPORT_KEEP_DAYS or past the desk's bounds, bundles past
    BUNDLE_KEEP_DAYS together with their unpacked files. A folder the disk
    does not let go keeps its bundle's row, for the next sweep to ask again,
    and holds nothing else back."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM support_reports WHERE received_at < now() - make_interval(days => %s)",
                    (REPORT_KEEP_DAYS,))
        dropped = trim_reports(cur)
    if dropped:
        logger.warning("support: %d event(s) past what the desk keeps dropped (%d a node, %d in all)",
                       dropped, REPORTS_PER_NODE, REPORTS_IN_ALL)
    old = db_query("""
        SELECT id::text AS id, extract_path FROM support_bundles
         WHERE received_at < now() - make_interval(days => %s)
    """, (BUNDLE_KEEP_DAYS,))
    removed = 0
    for bundle in old:
        try:
            if bundle["extract_path"] and Path(bundle["extract_path"]).exists():
                shutil.rmtree(bundle["extract_path"])
        except OSError as e:
            logger.error("support: bundle %s past retention stays, its files could not be removed: %s",
                         bundle["id"], e)
            continue
        db_execute("DELETE FROM support_bundles WHERE id = %s", (bundle["id"],))
        removed += 1
    if removed:
        logger.info("support: %d bundle(s) past retention removed", removed)
