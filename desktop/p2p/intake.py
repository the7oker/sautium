"""How much this node takes from peers (PEER-INPUT-1, 2026-12-23): the bytes
one walk run reads from them, and the room kept free on the database's disk.

A seal says who made a record, never how many there may be. Both rules bound
what comes from peers alone — the walk's pulls and a carry push:
the owner's scan, analysis and imports go on. Shared by the launcher and the
Docker backend.
"""

import json
import logging
import shutil
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import psycopg2

logger = logging.getLogger(__name__)

# What one run takes in pull answers, unpacked: from one peer, from all of
# them. A song's segments are 0.15 MB of it, so a peer gives some 7,000 songs
# a run; what is left is asked for by the next one.
PEER_RUN_MAX_BYTES = 1024 ** 3
RUN_MAX_BYTES = 2 * 1024 ** 3
# Free on the database's disk, under which nothing more is taken, and the room
# it takes to go on: a disk that wavers about the floor is one condition.
FLOOR_BYTES = 5 * 1024 ** 3
REOPEN_BYTES = 6 * 1024 ** 3

# Stands in user_settings while nothing is taken: {"since": …}. Written by the
# process that asks peers and serves them, read by the one that has the
# notices (backend/routers/settings._notice_items).
STATE_KEY = "intake.no_room"

# A file Docker mounts into every container from its data root, where the
# database's volume lies too (backend/dump_common._ON_DOCKERS_DISK)
_ON_DOCKERS_DISK = Path("/etc/hostname")

_short: Optional[bool] = None       # what the row says, once this process has settled it
_settling = threading.Lock()        # held by the one thread that settles; no other waits for it


def free_bytes() -> Optional[int]:
    """Free on the disk the database is on; None where it cannot be read. A
    launcher's database lies in its data folder; on Docker Desktop the answer
    is the disk of its virtual machine, which is all a container sees."""
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        path = _ON_DOCKERS_DISK
    else:
        from desktop.config_manager import get_data_dir
        path = get_data_dir()
    try:
        return shutil.disk_usage(path).free
    except OSError as e:
        logger.warning("free space of the database's disk not read (%s)", e)
        return None


def _is_short(free: Optional[int], was: Optional[bool]) -> bool:
    return free is not None and free < (REOPEN_BYTES if was else FLOOR_BYTES)


def has_room(dsn: str) -> bool:
    """Whether the disk takes more from peers, read now. A caller
    never waits for the row another is writing, and one that could not be
    written is the next call's to settle."""
    free = free_bytes()
    short = _is_short(free, _short)
    if short != _short and _settling.acquire(blocking=False):
        try:
            short = _settle(dsn, free)
        except psycopg2.Error as e:
            logger.warning("the room on the database's disk is not on record (%s)", e)
        finally:
            _settling.release()
    return not short


def _settle(dsn: str, free: Optional[int]) -> bool:
    """The row as the disk is, by what stood in it: an earlier run of this
    process may have left one. One that came or went wakes the notices."""
    global _short
    conn = psycopg2.connect(dsn)
    try:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM user_settings WHERE key = %s", (STATE_KEY,))
            stood = cur.fetchone() is not None
            short = _is_short(free, stood)
            if short and not stood:
                cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb) "
                            "ON CONFLICT (key) DO NOTHING",
                            (STATE_KEY, json.dumps({"since": datetime.now(timezone.utc).isoformat()})))
            elif stood and not short:
                cur.execute("DELETE FROM user_settings WHERE key = %s", (STATE_KEY,))
            if short != stood:
                cur.execute("NOTIFY sautium_notices")
    finally:
        conn.close()
    _short = short
    if short and not stood:
        logger.warning("%.1f GB free on the database's disk, under %d GB: nothing is taken from peers "
                       "until there are %d GB", free / 1024 ** 3, FLOOR_BYTES // 1024 ** 3,
                       REOPEN_BYTES // 1024 ** 3)
    elif stood and not short:
        logger.info("room on the database's disk again: peers are asked as before")
    return short


class Closed(Exception):
    """Nothing more is taken: `why` — "peer_budget" (this peer's share of the
    run is spent), "run_budget", "no_room"."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


SAID = {
    "peer_budget": "it gave all that one peer may in a run",
    "run_budget": "the run has taken all that one takes from peers",
    "no_room": "the database's disk is short of room",
}


class Intake:
    """One run's account of what it took. A peer is its key: an account's
    nodes share one, and so do an address's many ports."""

    def __init__(self, dsn: str):
        self._dsn = dsn
        self._took: Counter = Counter()

    def closed(self, peer: str = "") -> Optional[str]:
        """Why nothing more is taken from `peer` now, or None."""
        if self._took.total() >= RUN_MAX_BYTES:
            return "run_budget"
        if self._took[peer] >= PEER_RUN_MAX_BYTES:
            return "peer_budget"
        return None if has_room(self._dsn) else "no_room"

    def took(self, peer: str, size: int) -> None:
        self._took[peer] += size
