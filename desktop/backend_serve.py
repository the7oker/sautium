"""How the launcher runs the backend: uvicorn, as `python -m uvicorn main:app`
would, plus the one thing the CLI cannot do — say when the server is bound
and serving. The launcher LISTENs on READY_CHANNEL (service_manager,
_await_ready) instead of polling /health; the token it passes in
SAUTIUM_START_TOKEN tells this start from an earlier one's. Docker runs
uvicorn directly and needs none of it.

Both ends of the signal live here, so the channel is written once. Light at
import: the launcher's interpreter imports this module and has no uvicorn.

    python -m desktop.backend_serve <port>     (cwd: backend/)
"""

import os
import sys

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
                announce_ready(settings.database_url, token)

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
