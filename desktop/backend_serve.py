"""How the launcher runs the backend: uvicorn, as `python -m uvicorn main:app`
would, plus the one thing the CLI cannot do — say when the server is bound
and serving. The launcher LISTENs on READY_CHANNEL (service_manager,
_await_ready) instead of polling /health; the token it passes in
SAUTIUM_START_TOKEN tells this start from an earlier one's. Docker runs
uvicorn directly and needs none of it.

Both ends of the signal live here, so the channel is written once. Light at
import: the launcher's interpreter imports this module and has no uvicorn.

And the other way, what the launcher tells its backend (B-390): which of the
launcher's own LISTEN loops stopped after an error, for More › This machine
to say beside the backend's own (db_pool.listen_stopped) — the loops run in
the launcher's process, which no page reads. Sending needs no listener on
the launcher's side: STOPPED_CHANNEL carries the whole set every time, and
each side says its word whenever its own LISTEN is made — the backend asks
on ASK_CHANNEL, the launcher tells — so whichever connects second is heard
by the first. A backend's start is told too (service_manager._backend_up),
which the backend announces only once it listens.

    python -m desktop.backend_serve <port> <data folder>     (cwd: backend/)

The data folder is read by the launcher alone, off the command line of a
backend whose launcher is gone (service_manager._left_backend).
"""

import asyncio
import json
import logging
import os
import re
import sys
import threading
from datetime import datetime, timezone
from typing import Callable, Optional, Sequence

logger = logging.getLogger(__name__)

READY_CHANNEL = "sautium_backend"


def listen_for_ready(dsn: str):
    """The launcher's end: a connection LISTENing on READY_CHANNEL. Open it
    before the spawn — a backend that comes up fast must not NOTIFY into
    nobody."""
    import psycopg2
    conn = psycopg2.connect(dsn, connect_timeout=5)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(f"LISTEN {READY_CHANNEL}")
    return conn


# Whether a one-time step of the node's start is at work: scripts/host_agent.
# _steps_sql's question, whose module no Windows can import, asked here for the
# last two minutes (a test holds the two together)
STEPS_SQL = """
    SELECT (coalesce(bool_or(application_name = 'sautium-one-time-steps'), false)
            AND coalesce(bool_or(state_change > clock_timestamp() - interval '120 seconds'
                                 OR (state = 'active' AND wait_event_type IS DISTINCT FROM 'Lock')), false))
        OR EXISTS (SELECT FROM _schema_migrations
                   WHERE applied_at > clock_timestamp() - interval '120 seconds')
      FROM pg_stat_activity
     WHERE datname = current_database() AND backend_type = 'client backend' AND pid <> pg_backend_pid()"""


def steps_at_work(dsn: str) -> bool:
    """The launcher's end: STEPS_SQL, asked of the node's own database."""
    import psycopg2
    conn = psycopg2.connect(dsn, connect_timeout=5)
    try:
        with conn.cursor() as cur:
            cur.execute(STEPS_SQL)
            return cur.fetchone()[0]
    finally:
        conn.close()


def announce_ready(dsn: str, token: str) -> None:
    """The backend's end, once uvicorn is bound."""
    import psycopg2
    conn = psycopg2.connect(dsn)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_notify(%s, %s)", (READY_CHANNEL, token))
    finally:
        conn.close()


STOPPED_CHANNEL = "sautium_launcher_stopped"
ASK_CHANNEL = "sautium_launcher_ask"
# The launcher's LISTEN loops (desktop/p2p/p2p_manager.py): chat, support,
# identity and relay; the sync triggers. A closed set: the backend says
# nothing else on the launcher's behalf
P2P_LOOP = "launcher-p2p-listen"
SYNC_LOOP = "launcher-sync-listen"
LAUNCHER_LOOPS = (P2P_LOOP, SYNC_LOOP)
# The bounds the backend holds a word to. A loop stops once per channel at
# most and once more for its own bug, so a true set stays far under them,
# and under PostgreSQL's 8000-byte NOTIFY payload
_MAX_PAYLOAD = 8000
_MAX_STOPS = 32
_MAX_CHANNELS = 32
_CHANNEL = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_ERROR = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")


class LoopsStopped:
    """The launcher's end: what stopped listening in the launcher's process,
    by its loop's name — the shape of the backend's own record — and its
    word to the backend. One per launcher process (the ServiceManager's),
    handed to each P2PManager it runs. One sender sends every word, the set
    as it is when it goes: a manager that went cannot say an older set after
    its successor's, words asked for while one is on its way go as one, and
    no caller — the P2P event loop among them — waits on the database."""

    def __init__(self, dsn: Callable[[], str]):
        self._dsn = dsn
        self._said = threading.Condition()     # the record and the words owed
        self._stopped: dict = {}
        self._owed = 0                         # words asked for
        self._sent = 0                         # of them, gone (or refused)
        self._sender: Optional[threading.Thread] = None

    def stopped(self, name: str, channels: Sequence[str], e: BaseException) -> None:
        """`name`'s `channels` heard no more, after `e` (sync_walk.listen's
        on_stopped, on the loop): kept, and the backend told."""
        with self._said:
            entry = self._stopped.setdefault(name, {"name": name, "stops": []})
            entry["stops"].append({"channels": list(channels), "error": type(e).__name__,
                                   "at": datetime.now(timezone.utc).isoformat()})
        self.tell()

    def reset(self) -> None:
        """A P2PManager starts its loops anew: none of them stopped. Its
        loops tell the backend once they listen — until then they do not."""
        with self._said:
            self._stopped.clear()

    def tell(self) -> None:
        """The set to the backend, by the sender: callers are an event loop,
        the backend's start and the loops' handlers."""
        with self._said:
            self._owed += 1
            if self._sender is None:
                self._sender = threading.Thread(target=self._send_owed, daemon=True,
                                                name="tell-backend-stopped")
                self._sender.start()
            self._said.notify_all()

    def _send_owed(self) -> None:
        while True:
            with self._said:
                self._said.wait_for(lambda: self._sent < self._owed)
                owed = self._owed
                payload = json.dumps(sorted(self._stopped.values(), key=lambda e: e["name"]),
                                     separators=(",", ":"))
            self._send(payload)
            with self._said:
                self._sent = owed
                self._said.notify_all()

    def _send(self, payload: str) -> None:
        import psycopg2
        try:
            conn = psycopg2.connect(self._dsn(), connect_timeout=5)
            try:
                conn.autocommit = True
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_notify(%s, %s)", (STOPPED_CHANNEL, payload))
            finally:
                conn.close()
        except psycopg2.Error as e:
            # The backend asks again when its LISTEN is made again, and each
            # loop of this process tells it once its own is
            logger.warning("The backend was not told what stopped listening here: %s", str(e).strip())


def read_stopped(payload: str) -> Optional[list]:
    """The backend's end: the launcher's set as its record holds one (by
    name, each stop's channels, error and moment), or None for a word that
    is not one — the boundary, so every name is the closed set's and every
    field bounded."""
    if len(payload) > _MAX_PAYLOAD:
        return None
    try:
        entries = json.loads(payload)
    except (ValueError, RecursionError):        # nesting past the decoder's depth
        return None
    if not isinstance(entries, list) or len(entries) > len(LAUNCHER_LOOPS):
        return None
    said, names = [], set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"name", "stops"}:
            return None
        name, stops = entry["name"], entry["stops"]
        if name not in LAUNCHER_LOOPS or name in names or not isinstance(stops, list) \
                or not 0 < len(stops) <= _MAX_STOPS:
            return None
        names.add(name)
        kept = []
        for stop in stops:
            if not isinstance(stop, dict) or set(stop) != {"channels", "error", "at"}:
                return None
            channels, error, at = stop["channels"], stop["error"], stop["at"]
            if not isinstance(channels, list) or len(channels) > _MAX_CHANNELS \
                    or not all(isinstance(c, str) and _CHANNEL.fullmatch(c) for c in channels) \
                    or not isinstance(error, str) or not _ERROR.fullmatch(error) \
                    or not isinstance(at, str) or len(at) > 40:
                return None
            try:
                moment = datetime.fromisoformat(at)
            except ValueError:
                return None
            if moment.tzinfo is None:
                return None
            # In UTC: the page orders the stops by this text
            kept.append({"channels": channels, "error": error,
                         "at": moment.astimezone(timezone.utc).isoformat()})
        said.append({"name": name, "stops": kept})
    return said


def main() -> None:
    import uvicorn
    from config import LOGGING_CONFIG
    from serving import Server, served

    token = os.environ["SAUTIUM_START_TOKEN"]

    class AnnouncingServer(Server):
        async def startup(self, sockets=None):
            # Lifespan first (migrations, the model imports a pre-warming
            # profile holds the loop for), then the bind: when this returns
            # with `started`, a request is answered, not refused.
            await super().startup(sockets=sockets)
            if self.started:
                from config import settings
                await asyncio.to_thread(announce_ready, settings.database_url, token)

    served()
    # The app's logging from the start — main.py's import sets none: a stop
    # the server hears during the import is said too. Open requests get two
    # seconds, as in Docker (entrypoint.py): the event streams end as the
    # stop begins; the lifespan then waits for a benchmark putting HQPlayer
    # back (six at most) and for a pass inside a model at its seam
    # (main._join_passes), within the launcher's wait (service_manager,
    # desktop/node_stop.py).
    # proxy_headers off, as in Docker: uvicorn otherwise takes X-Forwarded-For
    # from any process of this machine as the client's address. Nothing on
    # this port authenticates by address (CLAUDE.md rule 5), and a TLS front
    # before it is a client like any other.
    config = uvicorn.Config("main:app", host="0.0.0.0", port=int(sys.argv[1]),
                            timeout_graceful_shutdown=2, log_config=LOGGING_CONFIG,
                            proxy_headers=False)
    try:
        AnnouncingServer(config).run()
    except KeyboardInterrupt:
        # The launcher stops the backend with SIGINT, which uvicorn raises
        # again as it leaves, stopped in order: a traceback in backend.log at
        # every stop otherwise
        pass


if __name__ == "__main__":
    main()
