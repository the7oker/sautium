"""A load of an offline database that was let onto a disk is let onto it again
at the next start, wherever the machine went off in it, and takes no more of
it than it would have uncut. An update cut before a table's change of place
left 6.9 GB no page showed, and every later try was refused its 12; a first
load cut with 22 GB in was refused the disk it was let onto.

The real loaders, over a database of the test's own and archives of a few
hundred kB. The disk is a model that starts with exactly the room the load
asks for, less what really stands: the folder's files, the tables, the working
ones; half a GB of it goes to others while the load runs."""

import types
from contextlib import contextmanager

import pytest

from tests import test_mb_cut_load_db as cut_db
from tests.test_mb_cut_load_db import NEW, OLD, Cut, _ended, node  # noqa: F401 (fixture)

import dump_common  # noqa: E402
import dump_job  # noqa: E402

mb = cut_db.mb


class Steps(dump_common.Hold):
    """The steps of a load as it makes them — each hold, each change of place,
    each run of index builds, before and after —, the machine going off at the
    `cut`th, and the most the load took of the disk at any."""

    def __init__(self, used):
        self._used, self.cut = used, None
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
        (node.data / "spool_mb_l_artist_url.tsv").write_bytes(b"1\t2\n" * 50_000)
    return types.SimpleNamespace(loader=mb, family="musicbrainz", node=node, data=node.data, publish=publish,
                                 empty=empty, parked=parked, tables="mb\\_%", version=lambda: mb.loaded_version())


@pytest.fixture
def load(request, monkeypatch):
    """The family's load on its model of a disk, stepped."""
    f = request.getfixturevalue(request.param)
    assert f.node.one("SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relname LIKE %s", f.tables)

    def used():
        return (sum(p.stat().st_size for p in f.data.iterdir())
                + int(f.node.one("SELECT sum(pg_total_relation_size(oid)) FROM pg_class "
                                 "WHERE relkind = 'r' AND relname LIKE %s", f.tables)))
    f.steps, f.disk = Steps(used), {}
    disk = f.disk
    monkeypatch.setattr("ml_stack.to_write", lambda: 0)
    monkeypatch.setattr(dump_common, "free_beside", lambda folder: disk["size"] - used())
    monkeypatch.setattr(dump_common, "free_in_database", lambda: disk["size"] - used())
    real = {"change_place": f.loader.change_place, "rebuild_indexes": f.loader.rebuild_indexes}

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

    def begin(first):
        """The node as the load finds it — nothing of the family there, or its
        older version —, on a disk with the room it asks for, to the byte."""
        f.steps.begin()
        f.empty()
        if not first:
            f.publish(OLD)
            disk["size"] = 10 ** 12
            f.loader.download_and_load(force=True)
        disk["size"] = used() + 10 ** 12
        disk["size"] = used() + f.loader.disk_budget()["required_gb"] * 10 ** 9
        f.publish(NEW)
        assert f.loader.disk_budget()["can_fit"]
        f.steps.begin()
    f.begin = begin
    store = {}
    f.job = dump_job.DumpJob(f.family, f.loader.__name__, f.family, read=store.get, write=store.__setitem__,
                             notify=lambda: None)
    return f


@pytest.mark.parametrize("first", [True, False], ids=["a first load", "an update"])
@pytest.mark.parametrize("load", ["musicbrainz"], indirect=True)
def test_a_load_let_in_once_is_let_in_again_wherever_it_was_cut(load, first):
    load.begin(first)
    load.loader.download_and_load(hold=load.steps)
    steps, peak = load.steps.count, load.steps.peak
    assert steps > 10 and load.version() == NEW

    for cut in range(1, steps + 1):
        load.begin(first)
        load.steps.begin(cut)
        with pytest.raises(Cut):
            load.loader.download_and_load(hold=load.steps)
        if load.loader.cut_short():
            load.parked()
        load.disk["size"] -= 500_000_000
        budget = load.loader.disk_budget()
        assert budget["can_fit"], f"cut at step {cut} of {steps}: {budget}"
        load.steps.begin()

        load.job.finish_cut()                       # the next start
        if not load.job.state["running"]:           # not begun yet: the download was cut, and is asked for again
            load.job.start()
        assert _ended(load.job) and load.job.state["error"] is None, (cut, load.job.state)
        held = load.loader.stats()
        assert load.version() == NEW and held["loaded"] and not held["cut"] and not held["working_bytes"], cut
        # Its largest table twice, where the load it finishes had it once, is over by all of it
        assert load.steps.peak < peak + held["size_bytes"] / 4, (cut, load.steps.peak, peak)
        assert not [p.name for p in load.data.iterdir() if p.name != "VERSION"], cut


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
        spool = node.data / "spool_mb_l_artist_url.tsv"
        spool.write_text("1\t2\n")
        mb.mend()
        assert node.one("SELECT to_regclass('mb_artist_loading')") is not None and spool.exists()
    finally:
        other.close()
    # The canon's readers hold it shared: they keep nothing from being dropped
    node.cur.execute("SELECT pg_advisory_lock_shared(%s)", (mb.MB_LOAD_LOCK_KEY,))
    mb.mend()
    assert node.one("SELECT to_regclass('mb_artist_loading')") is None and not spool.exists()
