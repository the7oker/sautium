"""A load of an offline database that was let onto a disk is let onto it again
at the next start, wherever the machine went off in it, and never writes more
than that disk holds. An update cut before a table's change of place left
6.9 GB no page showed, and every later try was refused its 12; a first load cut
with 22 GB in was refused the disk it was let onto.

The real loaders over a database of the test's own, on a model of a disk: a
byte of the archives and of the tables here stands for some ten thousand, so
that the whole of each family is as large as desktop/dump_sizes.py says, and
the disk has the room the load asks for, to the byte."""

import time
import types
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from tests import test_lb_cut_load_db as lb_db, test_mb_cut_load_db as cut_db
from tests.test_lb_cut_load_db import statistics  # noqa: F401 (fixture)
from tests.test_mb_cut_load_db import NEW, OLD, Cut, _ended, node  # noqa: F401 (fixture)

import dump_common  # noqa: E402
import dump_job  # noqa: E402

mb, lb = cut_db.mb, lb_db.lb
GB = 10 ** 9
OTHERS = GB // 2                # what the rest of the machine writes while the load runs: under its spare


def until(holds, seconds=20.0):
    deadline = time.monotonic() + seconds
    while not holds() and time.monotonic() < deadline:
        time.sleep(0.02)
    return holds()


class Steps(dump_common.Hold):
    """The steps of a load as it makes them — each hold, each change of place,
    each run of index builds, before and after —, the machine going off at the
    `cut`th, and the most the load had on the disk at any."""

    def __init__(self, used):
        self._used = used
        self.begin()

    def begin(self, cut=None):
        self.cut, self.count, self.peak = cut, 0, 0

    def __call__(self):
        self.count += 1
        self.peak = max(self.peak, self._used())
        if self.count == self.cut:
            raise Cut()
        return False


@pytest.fixture
def musicbrainz(node, monkeypatch):  # noqa: F811
    """The loader, a version of its archives on the disk whenever it is asked for."""
    monkeypatch.setattr(cut_db, "ROWS", 3000)
    # Rows, not indexes, are most of a table there: a comment of 250 letters each
    monkeypatch.setattr(cut_db, "_artist", lambda n, version, row=cut_db._artist: row(n, version).replace(
        "\t\t0\t", f"\t{'A comment. ' * 22}\t0\t"))
    sums = {}

    def publish(version):
        monkeypatch.setattr(mb, "latest_version", lambda: version)
        sums.update(node.publish(version))
    monkeypatch.setattr(mb, "expected_sha256", lambda version, archive: sums[archive])
    monkeypatch.setattr(mb, "download_resumable", lambda *a, **k: None)

    def empty():
        node.cur.execute("DELETE FROM user_settings WHERE key LIKE 'musicbrainz.%'")
        node.cur.execute("TRUNCATE mb_area, mb_artist, mb_tag")

    def parked():
        """What a killed process leaves of the members it had parked."""
        (node.data / mb._spool_names()[0].replace("*", "mb_l_artist_url")).write_bytes(b"1\t2\n" * 50_000)
    return types.SimpleNamespace(loader=mb, family="musicbrainz", node=node, data=node.data, publish=publish,
                                 empty=empty, parked=parked, tables="mb\\_%", old=OLD, new=NEW, largest="mb_artist")


@pytest.fixture
def listenbrainz(statistics):  # noqa: F811
    """The loader of the listening statistics, the same."""
    def empty():
        statistics.cur.execute("DELETE FROM user_settings WHERE key LIKE 'listenbrainz.%'")
        statistics.cur.execute("TRUNCATE lb_recording, lb_artist")
    return types.SimpleNamespace(loader=lb, family="listenbrainz", node=statistics, data=statistics.data,
                                 publish=lambda version: statistics.publish(version, 500), empty=empty,
                                 parked=lambda: None, tables="lb\\_%", old=lb_db.OLD, new=lb_db.NEW, largest=None)


@pytest.fixture
def load(request, monkeypatch):
    """The family's load, stepped, on its model of a disk."""
    f = request.getfixturevalue(request.param)

    def takes(like):
        return int(f.node.one("SELECT coalesce(sum(pg_total_relation_size(oid)), 0) FROM pg_class "
                              "WHERE relkind = 'r' AND relname LIKE %s", like))
    f.steps = Steps(lambda: takes(f.tables))
    real = {name: getattr(f.loader, name) for name in ("change_place", "rebuild_indexes", "table_stats")}

    @contextmanager
    def change_place(conn, progress_cb):
        f.steps()
        with real["change_place"](conn, progress_cb) as cur:
            yield cur
        f.steps()

    def rebuild_indexes(*asked, **how):
        f.steps()
        real["rebuild_indexes"](*asked, **how)
        f.steps()
    monkeypatch.setattr(f.loader, "change_place", change_place)
    monkeypatch.setattr(f.loader, "rebuild_indexes", rebuild_indexes)
    monkeypatch.setattr("ml_stack.to_write", lambda: 0)

    # The scale, off a first load nothing cuts
    f.empty()
    f.publish(f.new)
    archives = sum(p.stat().st_size for p in f.data.iterdir())
    before, sizes = takes(f.tables), f.loader.SIZES
    f.loader.download_and_load(hold=f.steps)
    whole = f.loader.stats()["size_bytes"]
    of_tables, of_files = sizes.tables * GB / whole, sizes.archive * GB / archives
    if f.largest:
        sizes = sizes._replace(twice=takes(f.largest) * of_tables / GB)
    else:
        # The staging tables are of a few listeners here: as much as they took, and the old ones beside the new
        staged = max(0, f.steps.peak - before - whole)
        sizes = sizes._replace(working=staged * of_tables / GB + sizes.tables + sizes.spare)
    monkeypatch.setattr(f.loader, "SIZES", sizes)

    def bytes_of(folder, pattern, count=dump_common.bytes_of):
        return int(count(folder, pattern) * (sizes.parked * GB / 200_000 if pattern.startswith("spool") else of_files))
    monkeypatch.setattr(dump_common, "bytes_of", bytes_of)
    monkeypatch.setattr(f.loader, "table_stats", lambda tables: {
        name: {**t, "bytes": int(t["bytes"] * of_tables)} for name, t in real["table_stats"](tables).items()})

    def used():
        return int(takes(f.tables) * of_tables) + bytes_of(str(f.data), "*.tar.*") + bytes_of(str(f.data), "spool*")
    f.steps, f.disk = Steps(used), {}
    monkeypatch.setattr(dump_common, "free_beside", lambda folder: f.disk["size"] - used())
    monkeypatch.setattr(dump_common, "free_in_database", lambda: f.disk["size"] - used())

    def begin(first):
        """The node as the load finds it — nothing of the family there, or its
        older version —, on a disk with the room it asks for."""
        f.empty()
        if not first:
            f.publish(f.old)
            f.disk["size"] = 1000 * GB
            f.loader.download_and_load(force=True)
        f.disk["size"] = used() + 1000 * GB
        f.disk["size"] = used() + f.loader.disk_budget()["required_gb"] * GB
        f.publish(f.new)
        assert f.loader.disk_budget()["can_fit"]
        f.steps.begin()
    f.begin = begin
    store = {}
    f.job = dump_job.DumpJob(f.family, f.loader.__name__, f.family, read=store.get, write=store.__setitem__,
                             notify=lambda: None)
    return f


@pytest.mark.parametrize("first", [True, False], ids=["a first load", "an update"])
@pytest.mark.parametrize("load", ["musicbrainz", "listenbrainz"], indirect=True)
def test_a_load_let_in_once_is_let_in_again_wherever_it_was_cut(load, first):
    load.begin(first)
    load.loader.download_and_load(hold=load.steps)
    steps = load.steps.count
    assert steps > 10 and load.loader.loaded_version() == load.new and load.steps.peak <= load.disk["size"]

    for cut in range(1, steps + 1):
        load.begin(first)
        load.steps.begin(cut)
        with pytest.raises(Cut):
            load.loader.download_and_load(hold=load.steps)
        done = load.loader.loaded_version() == load.new and not load.loader.cut_short()
        if load.loader.cut_short():
            load.parked()
        load.disk["size"] -= OTHERS
        budget = load.loader.disk_budget()
        assert budget["can_fit"], f"cut at step {cut} of {steps}: {budget}"
        load.steps.begin()

        load.job.finish_cut()                       # the next start
        if not load.job.state["running"]:           # not begun yet: the download was cut, and is asked for again
            load.job.start()
        assert _ended(load.job) and load.job.state["error"] is None, (cut, load.job.state)
        held = load.loader.stats()
        assert load.loader.loaded_version() == load.new and held["loaded"], cut
        assert not held["cut"] and not load.loader.working_bytes(), cut
        over = (load.steps.peak - load.disk["size"]) / GB
        assert over <= 0, f"cut at step {cut} of {steps}: what finished it wrote {over:.1f} GB more than there is"
        # Cut after its last word is written, it has its archive left to remove: the next version's does it
        assert done or not [p.name for p in load.data.iterdir() if p.name != "VERSION"], cut


def test_a_load_that_failed_leaves_nothing_to_refuse_the_next_for(node, monkeypatch):  # noqa: F811
    """The process lives on: the working table is there, the disk is full,
    and a person presses Update."""
    node.publish(NEW)
    node.cur.execute("CREATE TABLE mb_artist_loading (LIKE mb_artist)")
    monkeypatch.setattr(mb, "disk_budget", lambda: {"can_fit": False, "required_gb": 12, "free_gb": 5.7})
    job = dump_job.DumpJob("musicbrainz", "mb_dump_load", "musicbrainz", read=lambda k: None,
                           write=lambda k, v: None, notify=lambda: None)
    job.start()
    assert _ended(job) and "insufficient disk" in job.state["error"]
    assert node.one("SELECT to_regclass('mb_artist_loading')") is None
    with pytest.raises(dump_job.InsufficientDisk):
        job.start()


def test_a_running_loads_working_tables_are_its_own(node, scratch_dsn):  # noqa: F811
    """A load by hand, in another process: its lock is held, and nothing waits for it."""
    import psycopg2
    other = psycopg2.connect(scratch_dsn)
    try:
        with other.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (mb.MB_LOAD_LOCK_KEY,))
        node.cur.execute("CREATE TABLE mb_artist_loading (LIKE mb_artist)")
        spool = node.data / mb._spool_names()[0].replace("*", "mb_l_artist_url")
        spool.write_text("1\t2\n")
        mb.mend()
        assert node.one("SELECT to_regclass('mb_artist_loading')") is not None and spool.exists()
    finally:
        other.close()
    # The canon's readers hold it shared: they keep nothing from being dropped
    node.cur.execute("SELECT pg_advisory_lock_shared(%s)", (mb.MB_LOAD_LOCK_KEY,))
    mb.mend()
    assert node.one("SELECT to_regclass('mb_artist_loading')") is None and not spool.exists()


@pytest.mark.parametrize("load,table", [("musicbrainz", "mb_artist_loading"), ("listenbrainz", "lb_stage_recording")])
def test_the_nodes_stop_ends_the_clearing_of_a_table_someone_reads(request, load, table, scratch_dsn):
    """A pg_dump by hand reads every table there is, a working one too."""
    import db_pool
    import psycopg2
    f = request.getfixturevalue(load)
    f.node.cur.execute(f"CREATE TABLE {table} (n int)")
    reader = psycopg2.connect(scratch_dsn)
    try:
        reader.cursor().execute(f"LOCK TABLE {table} IN ACCESS SHARE MODE")
        with ThreadPoolExecutor(1) as other:
            mend = other.submit(f.loader.mend)
            assert until(lambda: f.node.one("SELECT count(*) FROM pg_locks WHERE NOT granted "
                                            "AND relation = to_regclass(%s)", table))
            try:
                db_pool.end_waits()
                with pytest.raises(psycopg2.Error):
                    mend.result(10)
            finally:
                reader.close()
    finally:
        reader.close()
        f.node.cur.execute(f"DROP TABLE IF EXISTS {table}")


WORKING = pytest.mark.parametrize("load,table,key", [
    ("musicbrainz", "mb_artist_loading", "mb_artist_pkey_loading"),
    ("listenbrainz", "lb_recording_new", "lb_recording_new_pkey")])


@WORKING
def test_the_row_asks_a_working_table_nothing(request, load, table, key, scratch_dsn):
    """The page reads the row at each tick of a load. It asked for the size of what the load fills, and waited
    with a connection of the pool's in hand for whoever had that table to himself."""
    import psycopg2
    f = request.getfixturevalue(load)
    f.node.cur.execute(f"CREATE TABLE {table} (n int)")
    load = psycopg2.connect(scratch_dsn)
    try:
        load.cursor().execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
        with ThreadPoolExecutor(2) as page:
            asked = [page.submit(f.loader.stats), page.submit(f.loader.to_mend)]
            try:
                assert "cut" in asked[0].result(10) and asked[1].result(10)
            finally:
                load.close()
    finally:
        load.close()
        f.node.cur.execute(f"DROP TABLE IF EXISTS {table}")


@WORKING
def test_nobody_waits_for_a_key_to_be_built(request, load, table, key):
    """Its index is built and committed, under a lock that lets a size be read; the constraint, which has the
    table to itself, finds it on the disk. The server itself stops at the end of each of the two."""
    f = request.getfixturevalue(load)
    f.publish(f.new)
    sql, step = f.node.cur.execute, 4242
    waits = lambda n: until(lambda: f.node.one(  # noqa: E731
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = %s AND objid = %s AND NOT granted",
        step, n))
    sql("CREATE SEQUENCE steps_of_a_key")
    sql(f"""CREATE FUNCTION at_a_step() RETURNS event_trigger LANGUAGE plpgsql AS $$ BEGIN
              IF EXISTS (SELECT 1 FROM pg_event_trigger_ddl_commands()
                          WHERE object_identity IN ('public.{table}', 'public.{key}'))
              THEN PERFORM pg_advisory_xact_lock_shared({step}, nextval('steps_of_a_key')::int); END IF; END $$""")
    sql("CREATE EVENT TRIGGER at_a_step ON ddl_command_end WHEN TAG IN ('CREATE INDEX', 'ALTER TABLE') "
        "EXECUTE FUNCTION at_a_step()")
    sql("SELECT pg_advisory_lock(%s, 1), pg_advisory_lock(%s, 2)", (step, step))
    try:
        with ThreadPoolExecutor(2) as other:
            running = other.submit(f.loader.download_and_load)
            try:
                assert waits(1)
                assert other.submit(f.loader.working_bytes).result(10) > 0
                sql("SELECT pg_advisory_unlock(%s, 1)", (step,))
                assert waits(2) and f.node.one("SELECT to_regclass(%s)", key) is not None
            finally:
                sql("SELECT pg_advisory_unlock_all()")
            assert running.result(60)["loaded"]
    finally:
        sql("DROP EVENT TRIGGER at_a_step")
        sql("DROP FUNCTION at_a_step")
        sql("DROP SEQUENCE steps_of_a_key")
