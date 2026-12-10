"""Persistent, cross-source cooldown for external APIs.

When a source refuses us — Last.fm's rate limit (error 29) or dead key,
Deezer's HTTP 429 or quota, MusicBrainz's 503 storm — or cannot be reached
at all, we stop asking it until a deadline, and we PERSIST the deadline so a
backend restart doesn't resume hammering an API that is still banning us.
Replaces the old in-memory-only 120s photo cooldown.

Design:
  - `arm(source, reason)` records a cooldown with exponential backoff
    (30 min → doubling → 24 h ceiling). Consecutive strikes without an
    intervening success escalate; `clear()` on a later success resets
    them, so an isolated hiccup stays short while a source that keeps
    banning us backs off harder. A source the node could not reach at all
    (`escalate=False`) holds the first window alone and leaves the
    strikes as the refusals left them.
  - A refusal's deadline is kept apart (`refused_until`): `refusing(source)`
    is the guard of what heeds the source's word alone — Last.fm's
    scrobbles and now-playing, which our own outage window never holds.
  - `cooling_down(source)` is the hot-path guard — a pure in-memory dict
    read (no DB round-trip per request/poll). The cache is warmed from
    the table at startup via `load_from_db()`, and `arm`/`clear` write
    the table and the caches under one lock, so the caches hold what the
    table holds.
  - State lives in `external_api_cooldown` (one row per source), so it
    survives restarts. Single-process backend → a module dict is a
    sufficient cache (same assumption as the rest of the app).

Sources are free-form: 'lastfm', 'deezer', 'musicbrainz', 'lrclib',
'genius', and a streaming provider's own (its manifest's cooldown_source).
"""

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from db_pool import db_query, db_query_one, db_execute

logger = logging.getLogger(__name__)

_BASE_SEC = 30 * 60          # first strike: 30 minutes
_CAP_SEC = 24 * 60 * 60      # ceiling: 24 hours

# source -> UTC deadline. Hot-path cache; the table is the source of truth.
_cache: dict[str, datetime] = {}
# source -> the last refusal's deadline (refused_until), the same way.
_refused: dict[str, datetime] = {}
# Held by arm() and clear() across the row's write and the cache's: two arms
# at once (a page's and the background's outage, an outage and a refusal)
# would otherwise leave the cache with the deadline the table did not keep.
_lock = threading.Lock()


@dataclass
class CooldownState:
    """Full known state of a source's rate-limit history — richer than the
    binary cooling_down() guard. Each consumer applies its OWN policy from it:
    enrichment just pauses while `active`, but a latency-sensitive consumer
    (e.g. streaming) can read `strikes` / `seconds_since_last_strike` to judge
    whether a source is chronically unstable and route around it in its
    fallback waterfall — even between cooldown windows."""
    source: str
    strikes: int                 # consecutive bans without an intervening success
    last_strike_at: datetime     # when arm() last fired
    cooldown_until: datetime     # deadline (may be in the past → expired, not yet cleared)
    reason: str

    @property
    def active(self) -> bool:
        """True while the cooldown window has not elapsed."""
        return self.cooldown_until > datetime.now(timezone.utc)

    @property
    def seconds_since_last_strike(self) -> float:
        return (datetime.now(timezone.utc) - self.last_strike_at).total_seconds()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def cooling_down(source: str) -> Optional[datetime]:
    """Return the active cooldown deadline for `source`, or None if free.

    Pure in-memory read — safe to call on every request / poll tick."""
    deadline = _cache.get(source)
    if deadline is not None and deadline > _now():
        return deadline
    return None


def refusing(source: str) -> Optional[datetime]:
    """The deadline of a refusal of `source`'s still standing, or None —
    blind to a window only an outage armed: the guard of a request the
    source alone may hold back (it costs nothing to send one it may not
    reach). Pure in-memory read, as cooling_down()."""
    deadline = _refused.get(source)
    if deadline is not None and deadline > _now():
        return deadline
    return None


def status(source: str) -> Optional[CooldownState]:
    """The full persisted state for a source (read from the table, so it
    survives even after the cooldown window lapses — the row lingers until a
    success clears it). Returns None only when the source has never been armed
    or a later success cleared it.

    Use this — not cooling_down() — when a caller needs the strike history to
    make its own routing decision (e.g. streaming skipping a chronically-banned
    provider in its fallback waterfall). cooling_down() stays the cheap
    in-memory guard for enrichment's simple pause-while-active behavior."""
    row = db_query_one(
        "SELECT source, strikes, updated_at, cooldown_until, reason "
        "FROM external_api_cooldown WHERE source = %(s)s",
        {"s": source},
    )
    if not row:
        return None
    return CooldownState(
        source=row["source"],
        strikes=row["strikes"],
        last_strike_at=row["updated_at"],
        cooldown_until=row["cooldown_until"],
        reason=row["reason"] or "",
    )


def arm(source: str, reason: str = "", escalate: bool = True) -> datetime:
    """Record a hit and return the cooldown's deadline.

    A refusal (`escalate`) backs off exponentially in consecutive strikes:
    30m, 1h, 2h, … capped at 24h. The strike count persists in the row;
    `clear()` resets it, so repeated bans without an intervening success
    back off progressively. Its window is the refusal's too
    (`refused_until`), and its re-arm is a new onset (`updated_at`, the
    notice's `since`).

    A source this node could not reach (escalate=False: no connection
    opened) holds the first window alone, however often: the backoff is
    from a party that refuses us, and an attempt that never reached it cost
    it nothing — a week offline ends with 30 minutes to wait, not a day.
    The strikes and the refusal's deadline stay as the refusals left them
    (a fresh row holds none), so the next refusal escalates from where the
    last one did; a longer window already armed is kept; and a row no
    success has cleared keeps its onset, its window lapsed or not — only a
    success ends the condition, so a night offline is one notice, not one
    every window."""
    with _lock:
        if escalate:
            prev = db_query_one(
                "SELECT strikes FROM external_api_cooldown WHERE source = %(s)s",
                {"s": source},
            )
            strikes = (prev["strikes"] + 1) if prev else 1
            dur = min(_BASE_SEC * (2 ** (strikes - 1)), _CAP_SEC)
            deadline = _now() + timedelta(seconds=dur)
            db_execute(
                """
                INSERT INTO external_api_cooldown
                    (source, cooldown_until, refused_until, reason, strikes, updated_at)
                VALUES (%(s)s, %(until)s, %(until)s, %(r)s, %(k)s, now())
                ON CONFLICT (source) DO UPDATE SET
                    cooldown_until = EXCLUDED.cooldown_until,
                    refused_until  = EXCLUDED.refused_until,
                    reason         = EXCLUDED.reason,
                    strikes        = EXCLUDED.strikes,
                    updated_at     = now()
                """,
                {"s": source, "until": deadline, "r": (reason or "")[:300], "k": strikes},
            )
            logger.warning(
                "%s cooling down %s (strike %d), until %s UTC: %s",
                source, _fmt_dur(dur), strikes, deadline.strftime("%Y-%m-%d %H:%M"), reason,
            )
            _refused[source] = deadline
        else:
            row = db_execute(
                """
                WITH armed AS (
                    INSERT INTO external_api_cooldown (source, cooldown_until, reason, strikes, updated_at)
                    VALUES (%(s)s, %(until)s, %(r)s, 0, now())
                    ON CONFLICT (source) DO UPDATE SET
                        cooldown_until = EXCLUDED.cooldown_until,
                        reason         = EXCLUDED.reason
                      WHERE external_api_cooldown.cooldown_until < EXCLUDED.cooldown_until
                    RETURNING cooldown_until, refused_until, updated_at = now() AS onset)
                SELECT cooldown_until, refused_until, TRUE AS moved, onset FROM armed
                UNION ALL
                SELECT cooldown_until, refused_until, FALSE, FALSE FROM external_api_cooldown
                 WHERE source = %(s)s AND NOT EXISTS (SELECT 1 FROM armed)
                """,
                {"s": source, "until": _now() + timedelta(seconds=_BASE_SEC),
                 "r": (reason or "")[:300]},
            )
            deadline = row["cooldown_until"]
            # the row's refusal, which a cold cache (a failed warm-up) lacks
            if row["refused_until"] is not None:
                _refused[source] = row["refused_until"]
            if not row["moved"]:
                _cache[source] = deadline   # a longer window stands
                return deadline
            (logger.warning if row["onset"] else logger.info)(
                "%s unreachable — cooling down %s, until %s UTC: %s",
                source, _fmt_dur(_BASE_SEC), deadline.strftime("%Y-%m-%d %H:%M"), reason,
            )
        _cache[source] = deadline
        # A cooldown is a user-visible condition (bios, photos, similars stop
        # arriving): the notices channel repaints from the table on this wake.
        db_execute("NOTIFY sautium_notices")
    return deadline


def clear(source: str) -> None:
    """Reset a source's cooldown after a successful call. No-op if the
    source was never armed (pure dict check → cheap on the hot path)."""
    if source not in _cache:
        return
    with _lock:
        if source in _cache:
            # the row first: a DELETE that fails leaves the caches saying
            # what the table still holds
            db_execute("DELETE FROM external_api_cooldown WHERE source = %(s)s", {"s": source})
            _cache.pop(source)
            _refused.pop(source, None)
            db_execute("NOTIFY sautium_notices")


def load_from_db() -> None:
    """Warm the in-memory cache from the persisted table at startup so a
    restart mid-cooldown doesn't resume hitting a still-banning source.
    Lapsed rows load too: cooling_down() ignores a past deadline, and clear()
    only finds a row it has cached — skipping them left a lapsed row's
    strikes to escalate the next ban forever after a restart."""
    rows = db_query("SELECT source, cooldown_until, refused_until FROM external_api_cooldown")
    for row in rows:
        _cache[row["source"]] = row["cooldown_until"]
        if row["refused_until"] is not None:
            _refused[row["source"]] = row["refused_until"]
    active = [r["source"] for r in rows if r["cooldown_until"] > _now()]
    if active:
        logger.info("Loaded %d active API cooldown(s) from DB: %s",
                    len(active), ", ".join(active))


def _fmt_dur(seconds: int) -> str:
    if seconds >= 3600:
        return f"{seconds // 3600}h"
    return f"{seconds // 60}m"
