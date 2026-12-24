"""Node-local diagnostic event log — the durable record behind support
reports and the `events` bundle scope (desktop/p2p/diag_protocol.py).

Every node records; the node's one shipper ships (desktop/p2p/diag_worker.py
— the launcher's P2PManager, or a Docker backend that owns its peer surface,
since 2026-11-21). Writers hand in an open psycopg2 connection; the insert
trigger (004_support_diagnostics.sql) NOTIFYs `sautium_diag`, which wakes the
shipper. Before the database exists — the first-run wizard, a PostgreSQL
start failure — events go to a spool file under <data_dir>/diag/ that the
launcher drains at its next successful start (a Docker backend starts after
its database: it spools nothing).

A new node's first steps — its first music folder, first scan, first track
played — are events too, each once in the node's life (`reached`: the
PRIMARY KEY of first_run_milestones decides), shipped at any age.

Also here: the per-warrant state machine on the receiving node
(receive_warrant → [decide] → mark_collected → mark_uploaded), whose PRIMARY
KEY is what makes a warrant single-use; a warrant naming a content scope
waits for the person's decision in between (AWAITS_THE_PERSON).

python -m desktop.p2p.diag_events --selftest [--dsn …]
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from desktop.p2p.diag_protocol import (CONTENT_SCOPES, FIRST_RUN_KINDS, REPORT_MAX_AGE_DAYS,
                                        REPORT_MAX_EVENTS, scrub_detail)

logger = logging.getLogger(__name__)

DIAG_DIRNAME = "diag"
SPOOL_FILENAME = "spool.jsonl"
SESSION_FILENAME = "session.json"
LOCAL_RETENTION_DAYS = 90

_SETTINGS_UPSERT = """
    INSERT INTO user_settings (key, value, updated_at)
    VALUES (%s, %s::jsonb, NOW())
    ON CONFLICT (key) DO UPDATE
        SET value = EXCLUDED.value, updated_at = NOW()
"""


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _commit(conn) -> None:
    if not conn.autocommit:
        conn.commit()


# ---------------------------------------------------------------------------
# The switch: "Share diagnostics with support"
# ---------------------------------------------------------------------------

# A row may be kept for, or leave for, support only while diagnostics are on
# and have not been switched since the row's moment (`since`): switching off
# withdraws whatever waits, and switching back on brings none of it back. An
# absent row is the default, on. The one rule every path below states.
SWITCH_ALLOWS = """NOT EXISTS (
    SELECT 1 FROM user_settings s
     WHERE s.key = 'support.diagnostics_enabled'
       AND (s.value = 'false'::jsonb OR s.updated_at > {since}))"""

WITHDRAWN = "withdrawn: diagnostics were switched off after it was collected or decided"

# A warrant that names a content scope and that the person has not decided
# on: nothing of it is collected or leaves. A bundle an earlier release
# collected for one before asking counts for nothing — the collection that
# counts follows the decision (decide clears it).
AWAITS_THE_PERSON = ("(w.scopes && ARRAY[" + ", ".join(f"'{s}'" for s in CONTENT_SCOPES)
                     + "]::text[] AND w.decided_at IS NULL)")


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

def record(conn, kind: str, detail: Optional[dict] = None,
           ts: Optional[str] = None, commit: bool = True) -> Optional[int]:
    """One event row, or none while diagnostics are off: nothing is recorded
    for support then, so switching back on sends nothing from that time. A
    spooled event (`ts`) older than the switch's last change is dropped too —
    whether the switch was on at its moment is not known. The detail is kept
    scrubbed (diag_protocol.scrub_detail): no email, address or path is
    stored for support, whatever a writer put in an error. The insert trigger
    NOTIFYs sautium_diag. `commit=False` leaves the row in the caller's open
    transaction, to stand or fall with what it reports."""
    clean = scrub_detail(json.loads(json.dumps(detail or {}, default=str)))
    with conn.cursor() as cur:
        cur.execute(f"""
            INSERT INTO diag_events (ts, kind, detail)
            SELECT coalesce(%(ts)s::timestamptz, now()), %(kind)s, %(detail)s::jsonb
             WHERE {SWITCH_ALLOWS.format(since="coalesce(%(ts)s::timestamptz, now())")}
            RETURNING id
        """, {"ts": ts or None, "kind": kind, "detail": json.dumps(clean)})
        row = cur.fetchone()
    if commit:
        _commit(conn)
    return row[0] if row else None


def reached(conn, milestone: str, detail: Optional[dict] = None,
            ts: Optional[datetime] = None) -> bool:
    """A new node's first step — `folder_added`, `scan_done`, `first_play`
    (first_run_milestones) — the first time it is taken: its row, the
    PRIMARY KEY deciding in one statement, and in the same transaction its
    event `first_run.<milestone>` (record: under the switch's rule like any).
    Every later time, nothing. The row stands whatever the switch says, so a
    step taken while diagnostics were off is never reported later as a
    first. `ts`: when it was taken, if not now. In the caller's transaction,
    with the write it reports. True when this call took it first."""
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO first_run_milestones (milestone, reached_at)
            VALUES (%s, coalesce(%s::timestamptz, now()))
            ON CONFLICT (milestone) DO NOTHING
            RETURNING 1
        """, (milestone, ts))
        first = cur.fetchone() is not None
    if first:
        record(conn, f"first_run.{milestone}", detail, ts=ts and ts.isoformat(), commit=False)
    return first


def record_or_spool(dsn: str, data_dir: Path, kind: str,
                    detail: Optional[dict] = None) -> bool:
    """Record through a short-lived connection; when the database is not
    there (PostgreSQL down, tables not yet migrated, first run) the event
    waits in the spool instead. True when it reached the database. A disk
    that takes no spool either costs the event, never the caller's work:
    the watchdog that records a crash restarts the backend, or shows the
    node down, after it."""
    import psycopg2
    try:
        conn = psycopg2.connect(dsn, connect_timeout=3)
        try:
            conn.autocommit = True
            record(conn, kind, detail)
        finally:
            conn.close()
        return True
    except psycopg2.Error as e:
        logger.debug("diag: database unavailable, spooling %s (%s)", kind, e)
    try:
        spool(data_dir, kind, detail)
    except OSError as e:
        logger.error("diag: %s lost — neither the database nor the spool took it (%s)", kind, e)
    return False


# An unreported row that may still leave: an incident younger than the
# report's age bound, a first step at any age (diag_protocol.FIRST_RUN_KINDS)
_SHIPPABLE = "(ts > now() - make_interval(days => %(days)s) OR kind = ANY(%(first_run)s))"


def drain_unreported(conn, max_age_days: int = REPORT_MAX_AGE_DAYS,
                     limit: int = REPORT_MAX_EVENTS) -> list:
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT id, kind, ts, detail
              FROM diag_events
             WHERE reported_at IS NULL
               AND {_SHIPPABLE}
               AND {SWITCH_ALLOWS.format(since="diag_events.ts")}
             ORDER BY id
             LIMIT %(limit)s
        """, {"days": max_age_days, "first_run": list(FIRST_RUN_KINDS), "limit": limit})
        return [{"id": r[0], "kind": r[1], "ts": r[2].isoformat(), "detail": r[3] or {}}
                for r in cur.fetchall()]


def mark_reported(conn, ids: Iterable[int]) -> None:
    ids = list(ids)
    if not ids:
        return
    with conn.cursor() as cur:
        cur.execute("UPDATE diag_events SET reported_at = now() WHERE id = ANY(%s)", (ids,))
    _commit(conn)


def pending_count(conn, max_age_days: int = REPORT_MAX_AGE_DAYS) -> int:
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT count(*) FROM diag_events
             WHERE reported_at IS NULL
               AND {_SHIPPABLE}
               AND {SWITCH_ALLOWS.format(since="diag_events.ts")}
        """, {"days": max_age_days, "first_run": list(FIRST_RUN_KINDS)})
        return int(cur.fetchone()[0])


def recent(conn, limit: int) -> list:
    """Newest-first rows for the `events` bundle scope, since diagnostics
    were last switched on — local-only fields included: the collector drops
    them unless the person sent the `logs` scope (diag_bundle.collect)."""
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT id, ts, kind, detail, reported_at
              FROM diag_events
             WHERE {SWITCH_ALLOWS.format(since="diag_events.ts")}
             ORDER BY id DESC LIMIT %s
        """, (limit,))
        return [{"id": r[0], "ts": r[1].isoformat(), "kind": r[2], "detail": r[3] or {},
                 "reported_at": r[4].isoformat() if r[4] else None}
                for r in cur.fetchall()]


def prune(conn, days: int = LOCAL_RETENTION_DAYS) -> int:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM diag_events WHERE ts < now() - make_interval(days => %s)", (days,))
        removed = cur.rowcount
        cur.execute("DELETE FROM diag_warrants WHERE expires_at < now() - make_interval(days => %s)",
                    (days,))
        removed += cur.rowcount
    _commit(conn)
    return removed


# ---------------------------------------------------------------------------
# Agent auth state observer — event-driven by the reads the UI already makes
# ---------------------------------------------------------------------------

_agent_state_cache: dict = {}
_agent_state_lock = threading.Lock()


def observe_agent_state(conn, agent: str, state: str, source: str = "settings") -> bool:
    """Record `agent.state_changed` when an agent's auth state differs from
    the last one seen. The baseline lives in user_settings so a restart
    does not re-announce; the first observation only seeds it. Returns
    True when an event was recorded."""
    key = f"support.agent_state.{agent}"
    with _agent_state_lock:
        if agent not in _agent_state_cache:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM user_settings WHERE key = %s", (key,))
                row = cur.fetchone()
            _agent_state_cache[agent] = row[0] if row else None
        previous = _agent_state_cache[agent]
        if previous == state:
            return False
        _agent_state_cache[agent] = state
    with conn.cursor() as cur:
        cur.execute(_SETTINGS_UPSERT, (key, json.dumps(state)))
    _commit(conn)
    if previous is None:
        return False
    return record(conn, "agent.state_changed",
                  {"agent": agent, "from": previous, "to": state, "source": source}) is not None


# ---------------------------------------------------------------------------
# Spool + session marker (<data_dir>/diag/) — for the moments without a DB
# ---------------------------------------------------------------------------

def diag_dir(data_dir: Path) -> Path:
    d = Path(data_dir) / DIAG_DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def spool(data_dir: Path, kind: str, detail: Optional[dict] = None) -> None:
    """Scrubbed as record() scrubs, before it is written: a node whose
    database stays down keeps the spool on disk."""
    clean = scrub_detail(json.loads(json.dumps(detail or {}, default=str)))
    line = json.dumps({"ts": _iso_now(), "kind": kind, "detail": clean}, ensure_ascii=False)
    with open(diag_dir(data_dir) / SPOOL_FILENAME, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def drain_spool(conn, data_dir: Path) -> int:
    """The spooled events recorded, and off the disk. A line that is not one,
    or that the database refuses, is dropped alone; when the database goes
    away in between, what it has not taken stays for the next start and what
    it has does not, so no event is recorded twice."""
    import psycopg2
    path = diag_dir(data_dir) / SPOOL_FILENAME
    if not path.exists():
        return 0
    # Lines as spool() ends them; splitlines() would cut one at any other mark
    left = [line for line in path.read_text(encoding="utf-8", errors="replace").split("\n")
            if line.strip()]
    count = 0
    try:
        while left:
            try:
                item = json.loads(left[0])
                record(conn, item["kind"], item.get("detail") or {}, ts=item.get("ts"))
                count += 1
            except (ValueError, KeyError, TypeError, AttributeError,
                    psycopg2.DataError, psycopg2.IntegrityError) as e:
                logger.warning("diag spool: dropped a line that cannot be recorded (%s)",
                               type(e).__name__)
            left.pop(0)
    finally:
        path.write_text("".join(line + "\n" for line in left), encoding="utf-8")
    return count


def write_session_marker(data_dir: Path, **extra) -> Optional[dict]:
    """Stamp this session (a launcher's, a Docker backend's); returns the
    PREVIOUS marker when one was left behind — the definition of an unclean
    shutdown."""
    path = diag_dir(data_dir) / SESSION_FILENAME
    previous = None
    if path.exists():
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            previous = {"corrupt": True}
    path.write_text(json.dumps({"started_at": _iso_now(), "pid": os.getpid(), **extra}),
                    encoding="utf-8")
    return previous


def clear_session_marker(data_dir: Path) -> None:
    path = diag_dir(data_dir) / SESSION_FILENAME
    try:
        path.unlink()
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
# Warrant state machine (receiving node)
# ---------------------------------------------------------------------------

def receive_warrant(conn, warrant: dict) -> dict:
    """First receipt inserts the row (ON CONFLICT decides — one statement,
    no read-then-write race); either way the current state comes back:
    {"fresh", "awaits", "withdrawn", "granted", "collected_at", "uploaded_at",
    "error"} — `awaits`: the person has yet to decide (AWAITS_THE_PERSON),
    `withdrawn`: they decided and the switch moved since, `granted`: the
    content scopes they ticked."""
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO diag_warrants (id, issuer, issued_at, expires_at, scopes, since)
            VALUES (%s, %s, to_timestamp(%s), to_timestamp(%s), %s, to_timestamp(%s))
            ON CONFLICT (id) DO NOTHING
            RETURNING id
        """, (warrant["id"], warrant["issuer"], int(warrant["issued_at"]),
              int(warrant["expires_at"]), list(warrant["scopes"]), warrant.get("since")))
        fresh = cur.fetchone() is not None
        cur.execute(f"""
            SELECT {AWAITS_THE_PERSON},
                   w.decided_at IS NOT NULL AND NOT {SWITCH_ALLOWS.format(since="w.decided_at")},
                   coalesce(w.granted, '{{}}'), w.collected_at, w.uploaded_at, w.error
              FROM diag_warrants w WHERE w.id = %s
        """, (warrant["id"],))
        awaits, withdrawn, granted, collected_at, uploaded_at, error = cur.fetchone()
    _commit(conn)
    return {"fresh": fresh, "awaits": awaits, "withdrawn": withdrawn, "granted": list(granted),
            "collected_at": collected_at, "uploaded_at": uploaded_at, "error": error}


def waiting_warrants(conn) -> list:
    """The requests the person has to decide on, oldest first: open, not
    decided, and received while diagnostics have stayed on since — one the
    switch withdrew is not asked about."""
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT w.id::text, w.scopes, w.since, w.issued_at, w.received_at, w.expires_at
              FROM diag_warrants w
             WHERE {AWAITS_THE_PERSON}
               AND w.error IS NULL AND w.uploaded_at IS NULL AND w.expires_at > now()
               AND {SWITCH_ALLOWS.format(since="w.received_at")}
             ORDER BY w.received_at
        """)
        return [{"id": wid, "scopes": list(scopes), "since": _iso(since),
                 "issued_at": _iso(issued), "received_at": _iso(received),
                 "expires_at": _iso(expires)}
                for wid, scopes, since, issued, received, expires in cur.fetchall()]


def decide(conn, warrant_id: str, send: Iterable[str]) -> bool:
    """The person's decision on a waiting request: `send` names the content
    scopes they ticked (what the warrant did not ask for is not kept);
    nothing ticked sends the structural part alone. False when the request
    no longer waits — decided already, closed, expired, or withdrawn by the
    switch. One statement: the decision and the wakes of the node's support
    worker (sautium_diag_consent) and the notices commit together."""
    with conn.cursor() as cur:
        cur.execute(f"""
            WITH decided AS (
                UPDATE diag_warrants w
                   SET decided_at = now(),
                       granted = ARRAY(SELECT s FROM unnest(w.scopes) s WHERE s = ANY(%(send)s)),
                       collected_at = NULL, size_bytes = NULL
                 WHERE w.id = %(id)s
                   AND {AWAITS_THE_PERSON}
                   AND w.error IS NULL AND w.uploaded_at IS NULL AND w.expires_at > now()
                   AND {SWITCH_ALLOWS.format(since="w.received_at")}
             RETURNING w.id)
            SELECT pg_notify('sautium_diag_consent', id::text), pg_notify('sautium_notices', '')
              FROM decided
        """, {"id": warrant_id, "send": list(send)})
        decided = cur.fetchone() is not None
    _commit(conn)
    return decided


def decided_uncollected(conn) -> list:
    """Requests the person decided on whose bundle is still to collect —
    what the support worker does on sautium_diag_consent: each as the
    warrant it was received as, with the content scopes granted. A decision
    the switch withdrew is not among them."""
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT id::text, issuer, extract(epoch FROM issued_at)::bigint,
                   extract(epoch FROM expires_at)::bigint, scopes,
                   extract(epoch FROM since)::bigint, granted
              FROM diag_warrants
             WHERE decided_at IS NOT NULL AND collected_at IS NULL
               AND error IS NULL AND uploaded_at IS NULL AND expires_at > now()
               AND {SWITCH_ALLOWS.format(since="decided_at")}
             ORDER BY decided_at
        """)
        return [({"id": wid, "issuer": issuer, "issued_at": issued, "expires_at": expires,
                  "scopes": list(scopes), "since": since}, list(granted))
                for wid, issuer, issued, expires, scopes, since, granted in cur.fetchall()]


def mark_collected(conn, warrant_id: str, size_bytes: int, began: datetime) -> None:
    """`began`: when the collection started — the moment the bundle's content
    is from, which may_upload measures the switch against."""
    with conn.cursor() as cur:
        cur.execute("UPDATE diag_warrants SET collected_at = %s, size_bytes = %s WHERE id = %s",
                    (began, int(size_bytes), warrant_id))
    _commit(conn)


def may_upload(conn, warrant_id: str) -> bool:
    """Whether a collected bundle may still leave: diagnostics on, and not
    switched since its collection began (SWITCH_ALLOWS) — and, for a warrant
    that asks the person, collected after they decided and not switched since
    their decision."""
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT {SWITCH_ALLOWS.format(since="coalesce(w.decided_at, w.collected_at)")}
                   AND NOT {AWAITS_THE_PERSON}
              FROM diag_warrants w
             WHERE w.id = %s AND w.collected_at IS NOT NULL
        """, (warrant_id,))
        row = cur.fetchone()
    return bool(row and row[0])


def mark_uploaded(conn, warrant_id: str) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE diag_warrants SET uploaded_at = now() WHERE id = %s", (warrant_id,))
    _commit(conn)


def mark_failed(conn, warrant_id: str, error: str) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE diag_warrants SET error = %s WHERE id = %s",
                    (str(error)[:500], warrant_id))
    _commit(conn)


def resumable_warrants(conn) -> list:
    """Collected, not yet uploaded, not failed, not expired, and not waiting
    for the person — what a master reconnect retries."""
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT w.id::text FROM diag_warrants w
             WHERE w.collected_at IS NOT NULL AND w.uploaded_at IS NULL
               AND w.error IS NULL AND w.expires_at > now()
               AND NOT {AWAITS_THE_PERSON}
             ORDER BY w.received_at
        """)
        return [r[0] for r in cur.fetchall()]


def last_warrant_at(conn) -> Optional[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT max(uploaded_at) FROM diag_warrants")
        row = cur.fetchone()
    return row[0].isoformat() if row and row[0] else None


# ---------------------------------------------------------------------------
# python -m desktop.p2p.diag_events --selftest
# ---------------------------------------------------------------------------

def _selftest(dsn: str) -> None:
    import select
    import uuid

    import psycopg2

    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    listener = psycopg2.connect(dsn)
    listener.autocommit = True
    with listener.cursor() as cur:
        cur.execute("LISTEN sautium_diag")

    wid = str(uuid.uuid4())
    created = []
    try:
        created.append(record(conn, "sync.failed", {"trigger": "selftest", "error": "boom"}))
        assert created[0] is not None, ("diagnostics are off on this node: nothing is recorded "
                                        "for support, so there is nothing to test")
        assert select.select([listener], [], [], 5)[0], "no NOTIFY within 5 s"
        listener.poll()
        assert any(n.channel == "sautium_diag" for n in listener.notifies), "wrong channel"

        pending = [e for e in drain_unreported(conn) if e["id"] in created]
        assert len(pending) == 1 and pending[0]["kind"] == "sync.failed"
        mark_reported(conn, [pending[0]["id"]])
        assert not [e for e in drain_unreported(conn) if e["id"] in created]

        now = int(time.time())
        warrant = {"id": wid, "issuer": "ab" * 32, "issued_at": now,
                   "expires_at": now + 600, "scopes": ["system"], "since": None}
        first = receive_warrant(conn, warrant)
        again = receive_warrant(conn, warrant)
        assert first["fresh"] and not again["fresh"], "PK did not decide first receipt"
        mark_collected(conn, wid, 123, datetime.now(timezone.utc))
        assert wid in resumable_warrants(conn)
        mark_uploaded(conn, wid)
        assert wid not in resumable_warrants(conn)
        assert receive_warrant(conn, warrant)["uploaded_at"] is not None
        print("selftest OK")
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM diag_events WHERE id = ANY(%s)", (created,))
            cur.execute("DELETE FROM diag_warrants WHERE id = %s", (wid,))
        listener.close()
        conn.close()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--dsn", default="postgresql://musicai:supervisor@localhost:5432/music_ai")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.selftest:
        _selftest(args.dsn)
    else:
        parser.print_help()
