"""The connections a node may hold to its PostgreSQL at once, counted over the
code (B-606 a): every pool at its ceiling, every listener, every connection a
thread or a program opens for itself. A pool that waits (db_pool.WaitedPool)
waits at its own ceiling: past PostgreSQL's nobody waits, the server refuses
whoever asks next. The sum of each runtime stays under
desktop/db_init.MAX_CONNECTIONS, which every compose file and the launcher's
postgresql.conf state. A pool that grows is counted by itself; a new place
that connects is refused here until HOLDERS says who holds it and how many at
once. A pool and the assistant's role have ceilings the code enforces; what
HOLDERS says of a job or a person's request is how many a node runs at once in
use, and the slack up to MAX_CONNECTIONS is for more.

The two runtimes: a Docker node (Windows, Linux, a Mac, a Pi) is one process,
which serves the peer surface too; a launcher's node is the backend and the
launcher, which has the peer surface.
"""

import ast
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for path in (REPO, REPO / "backend"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

pytest.importorskip("psycopg2")

from desktop import db_init  # noqa: E402

COMPOSE = ("docker-compose.yml", "docker-compose.wsl.yml", "docker-compose.mac.yml", "docker-compose.pi.yml")

# Whose: the backend of either runtime ("backend"), of a Docker node alone
# ("docker"), of a launcher's node alone ("launched"); the launcher's own
# process ("launcher"); the process with the peer surface, one in either
# runtime ("peer"). None: no node that serves holds it — a step of the start,
# before the pools open, or a command by hand (BY_HAND counts those).
HOLDERS = {
    # The jobs of a person or of the week, one of each kind at a time
    # (launcher._run_cli): a backup, a merge, an export and its plan, an import
    ("desktop/node_backup.py", "PgTarget.connect"): ("backend", 6),   # a backup's snapshot, its pg_dump and its Cancel; the others
    ("backend/share.py", "plan_import"): ("backend", 1),
    ("backend/share.py", "apply_import"): ("backend", 1),
    ("backend/seed_import.py", "load_again"): ("backend", 1),
    ("backend/routers/host.py", "_hold_the_making"): ("backend", 1),
    # Kept as long as the process lives, or for one short statement
    # A backup's hold, that of the one that takes its place, and the music's own;
    # the launcher's, which follows it. One is ended by another at a time
    ("desktop/p2p/load_meter.py", "LockSession.__init__"): ("backend", 4),
    ("desktop/p2p/load_meter.py", "LockSession._end_in_server"): ("backend", 1),
    ("backend/db_migrate.py", "recover_maintenance"): ("backend", 1),
    ("backend/db_migrate.py", "_end_in_server"): ("backend", 1),      # at the node's stop
    ("backend/db_pool.py", "WaitedPool._end_in_server"): ("backend", 1),
    ("backend/sign_audio.py", "connect"): ("backend", 2),             # the notary's, and a rotation's drain
    ("backend/main.py", "_get_announce_tail_uuids"): ("docker", 1),
    ("backend/diag_node.py", "_record_started"): ("docker", 1),
    ("desktop/backend_serve.py", "announce_ready"): ("launched", 1),
    ("desktop/backend_serve.py", "listen_for_ready"): ("launcher", 1),
    ("desktop/backend_serve.py", "steps_at_work"): ("launcher", 1),           # beside it, one at a time
    ("desktop/backend_serve.py", "LoopsStopped._send"): ("launcher", 1),
    ("desktop/launcher.py", "LauncherApp._record_node_started"): ("launcher", 1),
    ("desktop/launcher.py", "LauncherApp._tell_backend_key"): ("launcher", 1),
    ("desktop/p2p/diag_events.py", "record_or_spool"): ("launcher", 1),
    # P2PManager's own short reads and writes, on the executor: two at a time
    ("desktop/p2p/p2p_manager.py", "P2PManager._notify_blocking"): ("launcher", 1),
    ("desktop/p2p/p2p_manager.py", "P2PManager._searches_lyrics"): ("launcher", 0),
    ("desktop/p2p/p2p_manager.py", "P2PManager._kept_quiet_hours"): ("launcher", 0),
    ("desktop/p2p/p2p_manager.py", "P2PManager._write_settings_blocking"): ("launcher", 1),
    ("desktop/p2p/p2p_manager.py", "P2PManager._pick_up_blocking"): ("launcher", 0),
    ("desktop/p2p/p2p_manager.py", "P2PManager._load_p2p_bans"): ("launcher", 0),
    # The peer half: the walk and the two slice cycles, one run of each at a
    # time, their status and triggers beside them; chat; the DHT; diagnostics
    ("desktop/p2p/sync_walk.py", "_connect"): ("peer", 3),
    ("desktop/p2p/lb_slice_cycle.py", "_connect"): ("peer", 2),
    ("desktop/p2p/lb_slice_cycle.py", "import_batch"): ("peer", 1),
    ("desktop/p2p/mb_slice_cycle.py", "_connect"): ("peer", 2),
    ("desktop/p2p/chat_service.py", "ChatService._get_db"): ("peer", 1),
    ("desktop/p2p/chat_client.py", "ChatClient._write_settings_blocking"): ("peer", 1),
    ("desktop/p2p/dht_state.py", "DhtStateStore._held"): ("peer", 1),
    ("desktop/p2p/diag_worker.py", "DiagWorker._blocking"): ("peer", 1),
    ("desktop/diag_bundle.py", "collect"): ("peer", 1),
    ("desktop/p2p/intake.py", "_settle"): ("peer", 1),
    ("desktop/node_identity.py", "record_signing_key"): ("peer", 1),
    ("desktop/node_identity.py", "another_identity_at"): ("peer", 0),       # the same thread, one after another
    ("desktop/node_identity.py", "mend_info"): ("peer", 0),
    ("desktop/node_identity.py", "ensure_identity"): ("peer", 0),
    # An import's client in the backend (the seed's, a share's), the walk's
    # beside it in the peer half; a person's artist lookups, two at a time,
    # beside the slice cycle's client, each with a connection for its checks
    ("desktop/sync_client.py", "SyncClient._get_conn"): ("backend", 2),
    ("desktop/mb_slice_client.py", "MBSliceClient._get_conn"): ("backend", 3),
    ("desktop/mb_slice_client.py", "MBSliceClient._get_idconn"): ("backend", 3),
    # Counted by what they listen for (LISTENERS)
    ("backend/db_pool.py", "Listener._run"): None,
    ("desktop/p2p/sync_walk.py", "listen.connected"): None,
    # The start, before anything serves
    ("backend/canon/migrations.py", "_renormalize_tracks"): None,
    ("backend/db_migrate.py", "say_database_drift"): None,
    ("backend/db_migrate.py", "apply_pending"): None,
    ("backend/main.py", "test_db_connection"): None,
    ("backend/entrypoint.py", "_wait_for_database"): None,
    ("backend/entrypoint.py", "_settle_cut_restore"): None,
    ("desktop/db_init.py", "wait_until_accepting"): None,
    ("desktop/db_init.py", "_takes_password"): None,
    ("desktop/db_init.py", "create_database"): None,
    ("desktop/db_init.py", "settle_engine.session"): None,
    ("desktop/db_init.py", "run_migrations"): None,
    ("desktop/service_manager.py", "ServiceManager._wait_for_postgres"): None,
    # Commands by hand, and the selftests'
    ("backend/migrate_paths.py", "migrate_paths"): None,
    ("backend/readings.py", "main"): None,
    ("backend/seed_export.py", "main"): None,
    ("backend/sign_audio.py", "verify_all"): None,
    ("backend/withhold.py", "main"): None,
    ("desktop/p2p/contact_log.py", ""): None,
    ("desktop/p2p/diag_events.py", "_selftest"): None,
    ("desktop/p2p/identity_registry.py", "psycopg2_conn_factory"): None,
    # The assistant's role, whose limit the server holds (db_init.ASSISTANT_CONNECTIONS)
    ("backend/tools/execute_query.py", "_get_conn"): None,
    ("mcp/assistant_server.py", "_get_db"): None,
    ("mcp/postgres_server.py", "_connection"): None,
}

# A connection each, for the process's life
LISTENERS = {
    "artist-kin-listen": "backend", "album-credits-listen": "backend", "database-maintenance": "backend",
    "gear-research-listener": "backend", "library-counts": "backend", "slice-rebuild-listen": "backend",
    "mb-answers-listen": "backend", "witness-listener": "backend", "queue-files-listener": "backend",
    "mb-sources-sse": "backend", "gear-state-sse": "backend", "recommendations-listener": "backend",
    "chat-sse-listener": "backend", "sync-sse-listener": "backend", "sharing-listener": "backend",
    "diag-listen": "docker", "launcher-listen": "launched", "identity-born": "launched",
}
# The same on an event loop: (file, function) → whose, how many
LOOP_LISTENERS = {
    ("backend/main.py", "lifespan"): ("docker", 3),                   # the walk's, both slice cycles'
    ("desktop/p2p/p2p_manager.py", "P2PManager._listen_for_db_notifications"): ("launcher", 1),
    ("desktop/p2p/p2p_manager.py", "P2PManager._sync_notification_listener"): ("launcher", 1),
}
LISTEN_CALLS = {"sync_walk.listen", "sync_walk.listen_notifications"}

# A command by hand, the host agent's psql, and one to look with
BY_HAND = 3
# superuser_reserved_connections: a launcher's node connects as no superuser,
# but to ask what is free where the database is kept (dump_common.free_in_database),
# and that one takes a place of these
RESERVED = 3

RUNTIMES = {"docker": ("backend", "docker", "peer"),
            "launcher": ("backend", "launched", "launcher", "peer")}


def _calls():
    """(file, function, the call's name, the call) over what a node runs."""
    def walk(node, scope):
        for child in ast.iter_child_nodes(node):
            named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            if isinstance(child, ast.Call):
                yield ".".join(scope), ast.unparse(child.func), child
            yield from walk(child, [*scope, child.name] if named else scope)

    for top in ("backend", "desktop", "mcp"):
        for path in sorted((REPO / top).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for scope, name, call in walk(tree, []):
                yield path.relative_to(REPO).as_posix(), scope, name, call


def _pools() -> dict:
    """{whose: the connections of its pools, each at its ceiling}"""
    import database
    import db_pool
    from desktop.p2p import sync_server

    # The looks lane has a thread a core, six at most, whatever this machine has
    lanes = {**db_pool.LANES, "looks": 6}
    assert db_pool.LANES["looks"] <= 6
    orm = database.engine.pool
    return {"backend": (db_pool.MAX_CONNECTIONS + orm.size() + orm._max_overflow
                        + 2 * sum(n for name, n in lanes.items() if name != "peer")),
            # The bulk lane is the peer surface's routes alone (p2p_app)
            "docker": 2 * lanes["peer"],
            "launcher": sync_server.DB_POOL_MAX}


def _sums() -> dict:
    whose = dict.fromkeys(("backend", "docker", "launched", "launcher", "peer"), 0)
    for held, n in (*(h for h in HOLDERS.values() if h), *LOOP_LISTENERS.values()):
        whose[held] += n
    for held in LISTENERS.values():
        whose[held] += 1
    for held, n in _pools().items():
        whose[held] += n
    return {runtime: sum(whose[p] for p in parts) + db_init.ASSISTANT_CONNECTIONS + BY_HAND + RESERVED
            for runtime, parts in RUNTIMES.items()}


def test_every_place_that_connects_is_counted():
    sites, listeners, loops, pools = set(), [], {}, []
    for path, scope, name, call in _calls():
        last = name.rsplit(".", 1)[-1]
        if last == "connect" and name.startswith(("psycopg2.", "psycopg.")):
            sites.add((path, scope))
        elif last == "Listener":
            listeners.append(ast.literal_eval(call.args[0]))
        elif name in LISTEN_CALLS:
            loops[path, scope] = loops.get((path, scope), 0) + 1
        elif last in ("ThreadedConnectionPool", "WaitedPool", "LivePool", "SimpleConnectionPool", "create_engine"):
            pools.append((path, scope))
    assert sites == set(HOLDERS), "say in HOLDERS who holds it, and how many at once"
    assert sorted(listeners) == sorted(LISTENERS)
    assert loops == {site: n for site, (_, n) in LOOP_LISTENERS.items()}
    # What _pools adds up: a new one is added there
    assert sorted(pools) == [("backend/database.py", "make_engine"), ("backend/db_pool.py", "_get_pool"),
                             ("backend/db_pool.py", "_get_pool"), ("desktop/p2p/sync_server.py", "SyncServer._db")]


def test_no_module_connects_under_another_name():
    """The count above reads the calls by their modules' names."""
    drivers = {"psycopg2", "psycopg2.pool", "psycopg", "psycopg_pool", "asyncpg", "sqlalchemy.ext.asyncio"}
    hidden = {"connect", "listen", "listen_notifications", "AbstractConnectionPool"}
    found = []
    for top in ("backend", "desktop", "mcp"):
        for path in sorted((REPO / top).rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom) and (
                        (node.module in drivers or (node.module or "").endswith("sync_walk"))
                        and hidden & {a.name for a in node.names}
                        or node.module in ("asyncpg", "psycopg_pool", "sqlalchemy.ext.asyncio")):
                    found.append((path.relative_to(REPO).as_posix(), node.lineno))
                elif isinstance(node, ast.Import) and any(
                        a.name in ("asyncpg", "psycopg_pool") or (a.name in drivers and a.asname) for a in node.names):
                    found.append((path.relative_to(REPO).as_posix(), node.lineno))
    assert not found, "call it by its module's name, or teach _calls the new one"


def test_every_runtimes_sum_fits_its_postgresql():
    sums = _sums()
    # Eight free at the worst moment, on the runtime with the most
    assert max(sums.values()) <= db_init.MAX_CONNECTIONS - 8, sums
    # Not a number nobody needs either: a slot is some 80 kB of shared memory
    assert max(sums.values()) > db_init.MAX_CONNECTIONS - 50, sums


def test_every_runtimes_postgresql_states_the_number():
    yaml = pytest.importorskip("yaml")
    for name in COMPOSE:
        flags = yaml.safe_load((REPO / name).read_text(encoding="utf-8"))["services"]["postgres"]["command"].split()
        assert f"max_connections={db_init.MAX_CONNECTIONS}" in flags, name
    assert {p.name for p in REPO.glob("docker-compose*.yml")} == set(COMPOSE)


def _in_force(conf: str) -> int:
    """PostgreSQL takes a setting's last line."""
    return int(re.findall(r"(?im)^\s*max_connections\s*=\s*(\d+)", conf)[-1])


@pytest.mark.parametrize("held, wanted", [
    ("max_connections = 100\t\t\t# (change requires restart)\n", db_init.MAX_CONNECTIONS),      # initdb's
    ("#max_connections = 500\nmax_connections = 40\n", db_init.MAX_CONNECTIONS),
    ("max_connections = 100\nMax_Connections = 300\n", 300),                                    # raised by hand: kept
    (f"max_connections = {db_init.MAX_CONNECTIONS}\n", db_init.MAX_CONNECTIONS)])
def test_a_launchers_cluster_gets_the_number_once(tmp_path, monkeypatch, held, wanted):
    monkeypatch.setattr(db_init, "_pg_memory_tier", lambda: "")
    conf = tmp_path / "postgresql.conf"
    conf.write_text(held)
    db_init._ensure_conf_settings(tmp_path)
    first = conf.read_text()
    assert _in_force(first) == wanted
    db_init._ensure_conf_settings(tmp_path)
    assert conf.read_text() == first


def test_a_new_cluster_of_the_launchers_states_the_number(tmp_path, monkeypatch):
    monkeypatch.setattr(db_init, "_pg_memory_tier", lambda: "")
    conf = tmp_path / "postgresql.conf"
    conf.write_text("max_connections = 100\t\t\t# (change requires restart)\n")
    db_init._configure_postgresql_conf(tmp_path)
    first = conf.read_text()
    assert _in_force(first) == db_init.MAX_CONNECTIONS
    db_init._ensure_conf_settings(tmp_path)
    assert conf.read_text() == first
