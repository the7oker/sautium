"""A backup and whoever changes a table's place, side by side on a real
PostgreSQL (B-645).

The backup held read locks on every table from its count on, a load's DROP
TABLE waited for them, and pg_dump, started later, waited for the DROP: a ring
one side of which is a wait of the backup's own process, so PostgreSQL saw no
deadlock. The two stood for good, and behind the DROP everyone who read that
table.

The product's own create_backup, loads, Delete and migration runner. Who waits
for whom is PostgreSQL's word (pg_locks, pg_blocking_pids), never a time: a
join and a lock_timeout have a limit so that a red test ends.
"""

import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest

from tests.conftest import PG

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
import psycopg2.extensions  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402

mb = pytest.importorskip("mb_dump_load")
lb = pytest.importorskip("lb_dump_load")
bk = pytest.importorskip("backup")
import db_pool  # noqa: E402
import dump_common  # noqa: E402
import dump_job  # noqa: E402
import musicbrainz  # noqa: E402
from desktop import db_init, node_backup as nb, node_identity as ni  # noqa: E402

VERSION = "20261225-000000"
SEED = bytes(range(32))
LIMIT = 20.0                    # a red test's end, never a green one's proof
NEW = "Contemporary Noise Orchestra"


def _until(cond, what: str):
    deadline = time.monotonic() + LIMIT
    while not (got := cond()):
        assert time.monotonic() < deadline, f"never came: {what}"
        time.sleep(0.02)
    return got


def _archive(folder):
    """MusicBrainz's core archive, its artists alone."""
    none = r"\N"
    text = "\t".join(["1", "7a0e6a7c-0000-4000-8000-000000000001", NEW, NEW, *[none] * 9, "", "0", none, "f",
                      none, none]) + "\n"
    with tarfile.open(folder / f"mbdump-{VERSION}.tar.bz2", "w:bz2") as tar:
        info = tarfile.TarInfo("mbdump/artist")
        info.size = len(text.encode())
        tar.addfile(info, io.BytesIO(text.encode()))


class Job(threading.Thread):
    """`fn` on a thread of its own, its answer or its error kept."""

    def __init__(self, fn):
        super().__init__(daemon=True)
        self.fn, self.gave, self.error = fn, None, None
        self.start()

    def run(self):
        try:
            self.gave = self.fn()
        except BaseException as e:
            self.error = e


def _ended(*jobs):
    for job in jobs:
        job.join(LIMIT)
    assert not [j for j in jobs if j.is_alive()], "they wait for each other for good"
    for job in jobs:
        if job.error is not None:
            raise job.error


class Node:
    """One database of the test's own, holding one artist, and the backup of
    it, which stands where `stand_at` says: `start` — before anything —,
    `counted` — its numbers read, its pg_dump not started — or `dumping`,
    pg_dump at work with every table's read lock."""

    def __init__(self, dsn, folder, monkeypatch):
        monkeypatch.setattr(db_pool.settings, "postgres_db", psycopg2.extensions.parse_dsn(dsn)["dbname"])
        monkeypatch.setattr(db_pool, "_pool", None)
        for loader in (mb, lb):
            monkeypatch.setattr(loader, "_DATA", str(folder))
        monkeypatch.setattr(mb, "VERSION_PATH", str(folder / "VERSION"))
        _archive(folder)
        self.dsn, self.out = dsn, folder / "backups"
        self.conn = psycopg2.connect(dsn, application_name="the-test")
        self.conn.autocommit = True
        self.cur = self.conn.cursor()
        self.cur.execute("INSERT INTO mb_artist (id, name) VALUES (1, 'Contemporary Noise Ensemble')")
        # More than a pipe holds, so that a pg_dump nobody reads stands with its locks
        self.cur.execute("INSERT INTO user_settings (key, value) SELECT 'made.up.' || n, to_jsonb("
                         "(SELECT string_agg(md5(random()::text || n || k), '') FROM generate_series(1, 4000) k)) "
                         "FROM generate_series(1, 20) n")
        self.target = nb.PgTarget(host=PG["host"], port=PG["port"], user=PG["user"], password=PG["password"],
                                  dbname=self.one("SELECT current_database()"))
        self.said, self.stands, self.go = [], threading.Event(), threading.Event()
        self._asks = 0
        self.stand_at = "counted"

    def one(self, sql, *params):
        self.cur.execute(sql, params)
        return self.cur.fetchone()[0]

    def _progress(self, phase, **_fields):
        self.said.append(phase)
        self._asks = 0

    def _wait_ok(self):
        """The music, as it holds a backup at `stand_at`."""
        self._asks += 1
        at = "start" if not self.said else {("dumping", 1): "counted", ("dumping", 2): "dumping"}.get(
            (self.said[-1], self._asks))
        if at == self.stand_at and not self.go.is_set():
            self.stands.set()
            assert self.go.wait(6 * LIMIT)

    def backup(self, **kw):
        """A backup on its way, standing."""
        kw = {"wait_ok": self._wait_ok, "progress": self._progress, **kw}
        job = Job(lambda: nb.create_backup(self.out, target=self.target, seed=SEED, username="made-up", **kw))
        assert _until(lambda: self.stands.is_set() or not job.is_alive(), "the backup's stand")
        assert job.is_alive(), job.error
        if self.stand_at == "dumping":
            _until(lambda: self.locks("mb_artist", "AccessShareLock"), "pg_dump's locks")
        return job

    def load(self, **kw):
        return Job(lambda: mb.stream_load("mbdump", VERSION, tables=[("mb_artist", "artist")], **kw))

    def locks(self, table, mode):
        """The sessions that hold `table` so."""
        self.cur.execute("SELECT pid FROM pg_locks WHERE locktype = 'relation' AND granted AND mode = %s "
                         "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                         "AND relation = %s::regclass", (mode, table))
        return [pid for (pid,) in self.cur.fetchall()]

    def holds(self, pid):
        """The tables that session holds, however it does."""
        self.cur.execute("SELECT relation::regclass::text FROM pg_locks "
                         "WHERE pid = %s AND locktype = 'relation' AND granted", (pid,))
        return [table for (table,) in self.cur.fetchall()]

    def waiting(self):
        """Who waits for a lock in this database: {pid: whom it waits for}."""
        self.cur.execute("SELECT pid, pg_blocking_pids(pid) FROM pg_stat_activity "
                         "WHERE datname = current_database() AND wait_event_type = 'Lock'")
        return dict(self.cur.fetchall())

    def names(self):
        """A reader's question, answered or — behind a lock — refused in seconds."""
        self.cur.execute("SET lock_timeout = '5s'")
        self.cur.execute("SELECT name FROM mb_artist")
        return [name for (name,) in self.cur.fetchall()]

    def others(self):
        """The sessions of this database but the test's own, by their names."""
        return self.one("SELECT coalesce(array_agg(application_name), '{}') FROM pg_stat_activity "
                        "WHERE datname = current_database() AND backend_type = 'client backend' "
                        "AND pid <> pg_backend_pid()")

    def close(self):
        self.go.set()
        self.cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                         "WHERE datname = current_database() AND pid <> pg_backend_pid()")
        _until(lambda: not self.others(), "every session's end")
        db_pool.close_pool()
        self.cur.execute("DELETE FROM mb_artist; DELETE FROM mb_genre; DELETE FROM lb_recording; DELETE FROM lb_artist")
        self.cur.execute("DELETE FROM user_settings WHERE key LIKE 'made.up.%'")
        self.conn.close()


@pytest.fixture
def node(scratch_dsn, tmp_path, monkeypatch):
    n = Node(scratch_dsn, tmp_path, monkeypatch)
    try:
        yield n
    finally:
        n.close()


# ── the ring ─────────────────────────────────────────────────────────────────

def test_a_backup_that_waited_for_the_music_and_a_load_both_end(node):
    """The backup counted and waits for the music, a load has a table ready,
    the music stops and pg_dump starts."""
    backup = node.backup()
    load = node.load()
    _until(node.waiting, "the load's wait")
    node.go.set()
    _ended(backup, load)
    assert backup.gave["path"].exists() and node.names() == [NEW]


def test_whoever_asks_for_a_whole_table_makes_no_ring_with_a_backup(node):
    """Not a load: the peer surface alters its tables at each start, a person
    does by hand. The backup that has counted holds no table such a one could
    wait for."""
    backup = node.backup()
    other = psycopg2.connect(node.dsn, options="-c lock_timeout=5s")
    with other, other.cursor() as cur:
        cur.execute("ALTER TABLE mb_artist ADD COLUMN IF NOT EXISTS name TEXT")
    other.close()
    node.go.set()
    _ended(backup)


def test_what_the_manifest_counts_is_what_pg_dump_writes(node):
    """Rows that come between the count and pg_dump are in neither."""
    backup = node.backup()
    node.cur.execute("INSERT INTO user_settings (key, value) VALUES ('made.up.late', '1')")
    node.go.set()
    _ended(backup)
    listed = backup.gave["manifest"]["database"]["tables"]["user_settings"]
    assert listed == node.one("SELECT count(*) FROM user_settings") - 1
    dump = _database_member(backup.gave["path"])
    told = subprocess.run(["pg_restore", "-f", "-", "--data-only", "-t", "user_settings"], input=dump,
                          capture_output=True, check=True).stdout.decode()
    rows = told.split("FROM stdin;\n", 1)[1].split("\n\\.\n", 1)[0].split("\n")
    assert len(rows) == listed and "made.up.late" not in told


def _database_member(path) -> bytes:
    with open(path, "rb") as fp:
        reader = nb.BackupReader(fp)
        reader.unlock_with_seeds([SEED])
        reader.read_manifest()
        return next(m.read() for m in reader.members() if m.name == nb.DB_MEMBER)


# ── a reader, while a backup runs and a load wants to finish a table ─────────

def test_a_reader_answers_while_a_load_waits_for_a_backup(node):
    """pg_dump holds every table to its end; a DROP that waited for it held
    everyone who came to read the table after."""
    node.stand_at = "dumping"
    backup = node.backup()
    row = dump_job.DumpJob("musicbrainz", "mb_dump_load", "musicbrainz", read=lambda key: None,
                           write=lambda key, value: None, notify=lambda: None)
    row.state["running"] = True
    load = node.load(progress_cb=row.progress)
    (pid, whom), = _until(node.waiting, "the load's wait").items()
    # It waits for the backup's snapshot session, and holds no table meanwhile
    assert node.one("SELECT state FROM pg_stat_activity WHERE pid = %s", *whom) == "idle in transaction"
    assert node.holds(pid) == []
    assert node.names() == ["Contemporary Noise Ensemble"]
    assert load.is_alive() and row.load_active()
    assert (row.state["progress"], row.state["waiting"]) == (nb.BACKUP_WAIT, True)
    node.go.set()
    _ended(backup, load)
    assert node.names() == [NEW] and not row.state["waiting"] and row.state["progress"].startswith("Analyzing")


def test_a_backup_the_music_holds_from_its_start_holds_nobody(node):
    """The weekly one waits an evening through before it takes anything."""
    node.stand_at = "start"
    backup = node.backup()
    assert not node.said and not node.others()
    load = node.load()
    _ended(load)
    assert backup.is_alive() and node.names() == [NEW]
    node.go.set()
    _ended(backup)


def test_a_backup_that_begins_waits_for_a_change_of_place_before_its_snapshot(node):
    changing = psycopg2.connect(node.dsn)
    with changing.cursor() as cur:
        nb.take_tables(cur)
        node.stand_at = "never"
        backup = Job(lambda: nb.create_backup(node.out, target=node.target, seed=SEED, username="made-up"))
        whom, = _until(node.waiting, "the backup's wait").values()
        assert whom == [changing.info.backend_pid]
        cur.execute("UPDATE mb_artist SET name = 'changed before the snapshot'")
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('made.up.changed', '1')")
    changing.commit()
    changing.close()
    _ended(backup)
    assert (backup.gave["manifest"]["database"]["tables"]["user_settings"]
            == node.one("SELECT count(*) FROM user_settings"))


# ── the others who want a table to themselves ────────────────────────────────

RECORDING = "11111111-1111-4111-8111-111111111111"


def _filled(node):
    """ListenBrainz's package read into its new tables; and an older one's row in use."""
    node.cur.execute("INSERT INTO lb_recording (recording_mbid, listen_count, user_count, artist_mbids, dump_version) "
                     "VALUES (%s, 1, 1, '{}', 'old')", (RECORDING,))
    for table in lb.TABLES:
        node.cur.execute(f"CREATE TABLE {table}_new (LIKE {table} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)")
    node.cur.execute("INSERT INTO lb_recording_new (recording_mbid, listen_count, user_count, artist_mbids, dump_version) "
                     "VALUES (%s, 7, 1, '{}', %s)", (RECORDING, VERSION))


def _listenbrainz():
    with db_pool.get_conn() as conn:
        lb._put_in_use(conn, lb._noop)
    lb._mark_loaded(VERSION)


def test_both_databases_loads_wait_for_one_backup_and_nobody_for_them(node):
    _filled(node)
    node.stand_at = "dumping"
    backup = node.backup()
    loads = node.load(), Job(_listenbrainz)
    _until(lambda: len(node.waiting()) == 2, "both waits")
    assert node.names() == ["Contemporary Noise Ensemble"]
    assert node.one("SELECT dump_version FROM lb_recording") == "old"
    node.go.set()
    _ended(backup, *loads)
    assert node.names() == [NEW] and node.one("SELECT listen_count FROM lb_recording") == 7
    assert lb.loaded_version() == VERSION


def test_a_key_a_cut_load_left_out_waits_for_a_backup_before_its_table(node):
    """The mend at the next start: on a table in use, unlike a load's own build."""
    Path(mb._saved_ddl_path("mbdump")).write_text(json.dumps(dump_common.live_index_ddl(node.conn, ["mb_artist"])))
    node.cur.execute("ALTER TABLE mb_artist DROP CONSTRAINT mb_artist_pkey")
    node.stand_at = "dumping"
    backup = node.backup()
    mend = Job(mb.mend)
    pid, = _until(node.waiting, "the mend's wait")
    assert node.holds(pid) == [] and node.names() == ["Contemporary Noise Ensemble"]
    node.go.set()
    _ended(backup, mend)
    assert node.one("SELECT count(*) FROM pg_constraint WHERE conname = 'mb_artist_pkey'") == 1


@pytest.mark.parametrize("loader", [mb, lb], ids=["MusicBrainz", "ListenBrainz"])
def test_a_delete_beside_a_backup_is_refused_at_once_and_takes_nothing(node, loader, monkeypatch):
    monkeypatch.setattr(mb, "_rename_composers", lambda why: None)
    node.stand_at = "dumping"
    backup = node.backup()
    refused = Job(loader.delete_dump)
    refused.join(LIMIT)
    assert str(refused.error) == ("A backup is being made. Wait until it has finished, or cancel it, "
                                  "then delete the database.")
    assert node.names() == ["Contemporary Noise Ensemble"]
    node.go.set()
    _ended(backup)
    other = psycopg2.connect(node.dsn)              # another load, at its change of place
    with other.cursor() as cur:
        nb.take_tables(cur)
        refused = Job(loader.delete_dump)
        refused.join(LIMIT)
        assert str(refused.error) == "a dump load is running"
    other.close()
    assert loader.delete_dump()["deleted"]


def test_the_genre_list_is_stored_beside_a_backup(node, monkeypatch):
    monkeypatch.setattr(musicbrainz, "genre_names", lambda: ["ambient", "dub techno"])
    node.stand_at = "dumping"
    backup = node.backup()
    stored = Job(mb.load_genre_list)
    _ended(stored)
    assert backup.is_alive() and node.one("SELECT count(*) FROM mb_genre") == 2
    node.go.set()
    _ended(backup)


def test_a_migration_waits_for_a_backup_and_holds_nothing_meanwhile(node):
    name = node.one("SELECT filename FROM _schema_migrations ORDER BY id DESC LIMIT 1")
    node.cur.execute("DELETE FROM _schema_migrations WHERE filename = %s", (name,))
    node.stand_at = "dumping"
    backup = node.backup()
    said = []

    def migrate():
        conn = psycopg2.connect(node.dsn)
        try:
            return db_init.apply_migrations(conn, said.append)
        finally:
            conn.close()
    runner = Job(migrate)
    pid, = _until(node.waiting, "the runner's wait")
    assert node.holds(pid) == []
    assert said[-1] == nb.BACKUP_WAIT
    node.go.set()
    _ended(backup, runner)
    assert runner.gave == 1


def test_a_loads_own_tables_are_no_part_of_a_backup(node):
    """A cut load's leftover, which the next load drops at the start of a COPY
    that lasts minutes: pg_dump would wait for it, then not find it."""
    assert not nb.working_tables(node.conn)         # and no table of the node's bears such a name
    for table in ("mb_artist_loading", "lb_stage_recording", "lb_recording_new"):
        node.cur.execute(f"CREATE TABLE {table} (n int)")
    loading = psycopg2.connect(node.dsn)
    with loading.cursor() as cur:
        cur.execute("DROP TABLE mb_artist_loading, lb_stage_recording, lb_recording_new")
        node.stand_at = "never"
        backup = Job(lambda: nb.create_backup(node.out, target=node.target, seed=SEED, username="made-up"))
        _ended(backup)
    loading.commit()
    loading.close()
    listed = subprocess.run(["pg_restore", "--list"], input=_database_member(backup.gave["path"]),
                            capture_output=True, check=True).stdout.decode()
    assert " TABLE public mb_artist " in listed and not [
        line for line in listed.splitlines() if "_loading" in line or "lb_stage_" in line or "_new" in line]


# ── Cancel ───────────────────────────────────────────────────────────────────

@pytest.fixture
def held(node):
    """A session that keeps a table to itself and will not let it go: no load
    of ours, which would ask first."""
    conn = psycopg2.connect(node.dsn, application_name="the-holder")

    def hold(table="mb_artist", mode="ACCESS EXCLUSIVE"):
        conn.cursor().execute(f"LOCK TABLE {table} IN {mode} MODE")
    hold.release = conn.close
    yield hold
    conn.close()


def _only_the_holder(node):
    _until(lambda: node.others() == ["the-holder"], "the end of the backup's sessions")


def _cancelled(node, backup):
    """It ended as a cancelled one, with the holder still there: nothing of it
    in the database, on the disk or among the processes."""
    backup.join(LIMIT)
    assert not backup.is_alive(), "the Cancel did not end it"
    assert isinstance(backup.error, nb.Cancelled), backup.error
    _only_the_holder(node)
    assert not node.out.exists() or not list(node.out.iterdir())


def test_a_cancel_ends_a_pg_dump_that_waits_for_a_table(node, held):
    cancel = nb.CancelToken()
    backup = node.backup(cancel=cancel)
    held()
    node.go.set()
    _until(node.waiting, "pg_dump's wait")
    cancel.request()
    _cancelled(node, backup)


def test_a_cancel_ends_pg_dump_where_the_server_takes_no_more_connections(node, held, monkeypatch):
    """Its sessions cannot be ended then: the process is, and the backup with it."""
    def full(_self, **_kw):
        raise psycopg2.OperationalError("FATAL:  sorry, too many clients already")
    cancel = nb.CancelToken()
    backup = node.backup(cancel=cancel)
    held()
    node.go.set()
    _until(node.waiting, "pg_dump's wait")
    monkeypatch.setattr(nb.PgTarget, "connect", full)
    cancel.request()
    backup.join(LIMIT)
    assert isinstance(backup.error, nb.Cancelled) and not list(node.out.iterdir())


def test_a_cancel_ends_a_count_that_waits_for_a_table(node, held):
    held("user_settings")
    cancel = nb.CancelToken()
    node.go.set()
    backup = Job(lambda: nb.create_backup(node.out, target=node.target, seed=SEED, username="made-up", cancel=cancel))
    _until(node.waiting, "the count's wait")
    cancel.request()
    _cancelled(node, backup)


def test_a_cancel_ends_the_wait_for_a_change_of_place(node):
    changing = psycopg2.connect(node.dsn, application_name="the-holder")
    with changing.cursor() as cur:
        nb.take_tables(cur)
        cancel = nb.CancelToken()
        backup = Job(lambda: nb.create_backup(node.out, target=node.target, seed=SEED, username="made-up",
                                              cancel=cancel))
        _until(node.waiting, "the backup's wait")
        cancel.request()
        _cancelled(node, backup)
    changing.close()


def test_a_backup_that_fails_leaves_no_session_of_its_pg_dump(node, held):
    """With no Cancel: the disk full, or the weekly one giving its place to a
    person's."""
    def wait_ok():
        node._wait_ok()
        if node.said and node._asks == 2:
            _until(node.waiting, "pg_dump's wait")
            raise OSError(28, "No space left on device")
    backup = node.backup(wait_ok=wait_ok)
    held()
    node.go.set()
    backup.join(LIMIT)
    assert isinstance(backup.error, OSError)
    _only_the_holder(node)


def test_a_ctrl_c_ends_a_backup_made_by_hand_as_a_cancel_does(node, tmp_path):
    """Paused for the music. Its program was gone, and its session waited on
    in the server with the lock of the making: the node's next backup was
    refused, one being made, until the music stopped."""
    node.cur.execute("SELECT pg_advisory_lock(%s)", (bk.PLAYBACK_LOCK_KEY,))
    maker = subprocess.Popen([sys.executable, "-m", "backup", "create"], cwd=BACKEND, stdout=subprocess.PIPE,
                             env=_environment(node, tmp_path), stderr=subprocess.PIPE, text=True)
    try:
        _until(lambda: node.waiting() or maker.poll() is not None, "its wait for the music")
        assert maker.poll() is None, maker.communicate()
        maker.send_signal(signal.SIGINT)
        assert "KeyboardInterrupt" in maker.communicate(timeout=LIMIT)[1]
    finally:
        maker.kill()
    _until(lambda: not node.others(), "the end of the backup's sessions")
    assert node.one("SELECT pg_try_advisory_lock(%s)", bk.MAKING_LOCK_KEY)


# ── the node's stop ──────────────────────────────────────────────────────────

def _environment(node, tmp_path) -> dict:
    """That of a node's process, on this database and with an identity of its own."""
    key, folder = ni.key_from_seed(SEED), tmp_path / "identity"
    ni.write_account(folder, ni.new_account("made-up", "", source="form", anonymous=True))
    (folder / "node_ed25519.key").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ni.write_info(folder, {"node_id": "ab" * 32, "public_key_hex": ni.public_hex(key), "username": "made-up",
                           "invite_code": "made-up#0000-0000-0000"})
    return {**os.environ, "POSTGRES_DB": node.target.dbname, "P2P_IDENTITY_DIR": str(folder),
            "BACKUP_DIR": str(node.out), "DATA_DIR": str(tmp_path), "PYTHONPATH": f"{BACKEND}:{BACKEND.parent}"}


NODE = r"""
import sys, time, types
pages = types.ModuleType("routers.settings")            # the Library's streams, which nobody reads here
pages.notify_library_subscribers = lambda: None
pages._tell_library_streams = lambda what: None
sys.modules["routers.settings"] = pages
import backup_job
assert backup_job.start()
while backup_job._state["phase"] != "dumping":
    assert backup_job._state["running"], backup_job._state
    time.sleep(0.02)
print("dumping", flush=True)
sys.stdin.readline()                                    # the node's stop
"""


@pytest.mark.parametrize("end", ["stopped", "killed"])
def test_the_nodes_end_ends_its_backup_and_whatever_that_waits_for(node, held, tmp_path, end):
    """The Web UI's job, its own CLI and pg_dump. Stopped, the node waits for
    it: in a container its end is every process's, killed as it stands."""
    env = _environment(node, tmp_path)
    # What pg_dump alone asks for: the count reads the node's own schema
    node.cur.execute("CREATE SCHEMA made_up; CREATE TABLE made_up.held (n int)")
    try:
        held("made_up.held")
        parent = subprocess.Popen([sys.executable, "-c", NODE], cwd=BACKEND, env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)
        assert parent.stdout.readline() == "dumping\n"
        _until(node.waiting, "pg_dump's wait")
        if end == "stopped":
            parent.communicate("\n", timeout=LIMIT)
            assert parent.returncode == 0 and not list(node.out.iterdir())
        else:
            parent.kill()
            parent.communicate(timeout=LIMIT)
            _until(lambda: not list(node.out.iterdir()), "the backup's end")
        _only_the_holder(node)
    finally:
        held.release()
        node.cur.execute("DROP SCHEMA made_up CASCADE")


def test_a_stop_of_the_node_ends_a_loads_wait_for_a_backup(node):
    """Another program's backup: the node stops, and its load's wait would
    hold the pool's close, and its lock's request the load after it."""
    node.stand_at = "dumping"
    backup = node.backup()
    load = node.load()
    _until(node.waiting, "the load's wait")
    db_pool.end_waits()                             # the first word of main's shutdown
    load.join(LIMIT)
    assert not load.is_alive() and isinstance(load.error, psycopg2.Error)
    assert backup.is_alive() and not node.waiting()
    assert node.one("SELECT pg_try_advisory_xact_lock(%s)", mb.MB_LOAD_LOCK_KEY)
    assert node.names() == ["Contemporary Noise Ensemble"]
    db_pool.close_pool()
    node.go.set()
    _ended(backup)
    _ended(node.load())                             # and the next start's load finds nothing in its way
    assert node.names() == [NEW]


@pytest.mark.parametrize("asks", ["a load", "a Delete"])
def test_a_stop_of_the_node_ends_a_wait_for_anybody_who_reads_the_table(node, held, asks):
    """A psql left open, a pg_dump by hand: no backup of ours, so the lock
    that keeps one from a change of place is free, and the table is not."""
    held("mb_artist", "ACCESS SHARE")
    waits = node.load() if asks == "a load" else Job(mb.delete_dump)
    (pid, whom), = _until(node.waiting, "the wait").items()
    db_pool.end_waits()
    waits.join(LIMIT)
    assert not waits.is_alive() and isinstance(waits.error, psycopg2.Error)
    db_pool.close_pool()
    assert not node.waiting() and node.one("SELECT count(*) FROM pg_stat_activity WHERE pid = %s", pid) == 0
    held.release()
    assert node.names() == ["Contemporary Noise Ensemble"]
