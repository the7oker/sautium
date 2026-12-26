"""A person's Cancel over the real loaders (B-667): wherever it comes, the
tables in use are each whole, of one version, with every index they had, the
node takes nothing up by itself, and the next Download finishes it. And the
columns of a new version are looked at before any table changes place (B-669).

The loaders, their archives of a few rows and the model of a disk are those of
tests/test_dump_cut_room_db.py; no mirror is asked."""

import hashlib
import io
import tarfile
import time
from pathlib import Path

import pytest

from tests.test_dump_cut_room_db import Steps, lb, listenbrainz, load, mb, musicbrainz, until  # noqa: F401
from tests.test_lb_cut_load_db import statistics  # noqa: F401 (fixture)
from tests.test_mb_cut_load_db import NEW, OLD, _ended, _mirror, _night, job, node  # noqa: F401 (fixtures)

import dump_common  # noqa: E402
import dump_job  # noqa: E402

FAMILIES = pytest.mark.parametrize("load", ["musicbrainz", "listenbrainz"], indirect=True)


class Presses(Steps):
    """The steps of a load as its job makes them, a person's Cancel at the `cut`th."""

    def __init__(self, used, job):
        super().__init__(used)
        self.job, self.said = job, None

    def __call__(self):
        self.count += 1
        if self.count == self.cut:
            self.said = self.job.cancel()
        return False


def _tables(f):
    """What stands in the database: every table of the family's with its indexes, and the versions of its rows."""
    f.node.cur.execute("SELECT tablename, array_agg(indexname::text ORDER BY indexname) FROM pg_indexes "
                       "WHERE tablename LIKE %s GROUP BY 1", (f.tables,))
    indexes = dict(f.node.cur.fetchall())
    if f.family == "listenbrainz":
        versions = {t: f"SELECT array_agg(DISTINCT dump_version) FROM {t}" for t in lb.TABLES}
    else:
        versions = {t: f"SELECT array_agg(DISTINCT right(name, 15)) FROM {t}" for t in ("mb_area", "mb_artist")}
    return indexes, {t: f.node.one(sql) for t, sql in versions.items()}


@pytest.mark.parametrize("first", [True, False], ids=["a first load", "an update"])
@FAMILIES
def test_a_load_cancelled_at_any_step_leaves_every_table_whole(load, first, monkeypatch):  # noqa: F811
    job, steps = load.job, Presses(None, load.job)
    load.steps, music = steps, dump_job.Music.__call__
    monkeypatch.setattr(dump_job.Music, "__call__", lambda hold: steps() or music(hold))
    load.disk["size"] = 10 ** 18
    whole, _ = _tables(load)                    # as the fixture's own load left them

    def begins(cut=None):
        steps.begin()
        load.empty()
        job._read.__self__.clear()
        if not first:
            load.publish(load.old)
            load.loader.download_and_load(force=True)
        load.publish(load.new)
        steps.begin(cut)
        steps.said = None
        job.start()
        assert _ended(job), job.state
    begins()
    count = steps.count
    assert count > 10 and job.state["error"] is None and load.loader.loaded_version() == load.new

    seen = set()
    for cut in range(1, count + 1):
        begins(cut)
        assert job.state["error"] is None and not job.state["cancelling"], (cut, job.state)
        row, (indexes, versions) = job.section(), _tables(load)
        # Whatever it stopped: nothing half made, no index lost, no table of two versions
        assert indexes == whole, cut
        assert not load.loader.to_mend() and not load.loader.working_bytes(), cut
        assert all(v is None or len(v) == 1 for v in versions.values()), (cut, versions)
        if not first:
            assert all(versions.values()), (cut, versions)
        if not steps.said:                                          # too late: it is loaded, and nothing was stopped
            assert load.loader.loaded_version() == load.new and not row["stopped"] and not row["cut"], cut
            seen.add("loaded")
            continue
        assert row["stopped"] and row["loaded"] is not first, (cut, row)
        assert row["kept_bytes"], cut                               # the archives stay for the next one
        came = [t for t, v in versions.items() if v == [load.new]]
        if load.family == "listenbrainz":
            assert not came, (cut, versions)
        else:                                                       # else it is the older one whole, and served on
            assert row["load_cut"] is bool(came), (cut, versions)
        seen.add("loading" if row["load_cut"] else "download")

        steps.begin()
        job.finish_cut()                                            # the next start, and the night
        assert not job.state["running"] and not job.nightly_check(time.time() + 3600), cut
        assert _tables(load) == (indexes, versions), cut
        job.start()                                                 # and Download, or Update
        assert _ended(job) and job.state["error"] is None, (cut, job.state)
        assert load.loader.loaded_version() == load.new and _tables(load)[0] == whole, cut
        assert not load.loader.stats()["cut"] and not job.section()["stopped"], cut
    assert seen == {"loading", "download", "loaded"}, seen


@pytest.mark.parametrize("waits", ["a backup", "another load", "a reader of the table"])
@FAMILIES
def test_a_cancel_ends_a_wait_in_the_server_and_nothing_changes_place(load, waits, scratch_dsn):  # noqa: F811
    """An evening's backup, a load by hand, a psql left open: the wait itself hears nobody."""
    import psycopg2
    from desktop import node_backup
    load.begin(first=False)
    key = {"a backup": node_backup.TABLES_LOCK_KEY,
           "another load": mb.MB_LOAD_LOCK_KEY if load.family == "musicbrainz" else lb.LB_LOAD_LOCK_KEY}
    before = _tables(load)
    other = psycopg2.connect(scratch_dsn)
    cur = other.cursor()                                            # the node's own is the load's, in its thread

    def waiting():
        cur.execute("SELECT count(*) FROM pg_locks WHERE NOT granted")
        return cur.fetchone()[0]
    try:
        if waits in key:
            cur.execute("SELECT pg_advisory_lock(%s)", (key[waits],))
        else:
            cur.execute(f"SELECT 1 FROM {'mb_area' if load.family == 'musicbrainz' else 'lb_recording'}")
        load.job.start()
        assert until(waiting), load.job.state
        assert load.job.cancel()
        assert _ended(load.job, 5) and load.job.state["error"] is None
        assert load.job.section()["stopped"] and _tables(load) == before and not load.loader.to_mend()
        assert not waiting()
    finally:
        other.close()
    load.job.start()
    assert _ended(load.job) and load.job.state["error"] is None and load.loader.loaded_version() == load.new


def test_a_statement_of_minutes_is_ended_where_it_stands(listenbrainz, monkeypatch):  # noqa: F811
    """The staging's GROUP BY over every listener: nobody reads what it makes."""
    monkeypatch.setattr("ml_stack.to_write", lambda: 0)
    monkeypatch.setattr(lb, "disk_budget", lambda: {"can_fit": True, "required_gb": 1, "free_gb": 10})
    f, store = listenbrainz, {}
    job = dump_job.DumpJob("listenbrainz", "lb_dump_load", "listenbrainz", read=store.get,  # noqa: F811
                           write=store.__setitem__, notify=lambda: None)
    f.publish(NEW)
    f.node.cur.execute("CREATE FUNCTION at_length() RETURNS trigger LANGUAGE plpgsql AS "
                       "$$ BEGIN PERFORM pg_sleep(60); RETURN NULL; END $$")
    f.node.cur.execute("CREATE FUNCTION slows() RETURNS event_trigger LANGUAGE plpgsql AS $$ BEGIN "
                       "IF to_regclass('lb_recording_new') IS NOT NULL THEN CREATE TRIGGER t BEFORE INSERT "
                       "ON lb_recording_new FOR EACH STATEMENT EXECUTE FUNCTION at_length(); END IF; END $$")
    f.node.cur.execute("CREATE EVENT TRIGGER slows ON ddl_command_end WHEN TAG IN ('CREATE TABLE') "
                       "EXECUTE FUNCTION slows()")
    try:
        job.start()
        assert until(lambda: f.node.one("SELECT count(*) FROM pg_stat_activity WHERE wait_event = 'PgSleep'")), job.state
        pressed = time.monotonic()
        assert job.cancel() and _ended(job, 10) and time.monotonic() - pressed < 5
        assert job.state["error"] is None and not lb.to_mend() and not lb.stats()["loaded"]
        assert until(lambda: not f.node.one("SELECT count(*) FROM pg_stat_activity WHERE wait_event = 'PgSleep'"), 3)
    finally:
        f.node.cur.execute("DROP EVENT TRIGGER slows")
        f.node.cur.execute("DROP FUNCTION slows; DROP FUNCTION at_length CASCADE")


@FAMILIES
def test_the_kept_part_of_an_update_is_said_and_deleted_and_the_database_stays(load):  # noqa: F811
    load.begin(first=False)
    row, before = load.job.section(), _tables(load)
    assert row["loaded"] and not row["cut"] and row["cut_bytes"] is None
    assert row["kept_bytes"] == load.loader.cut_bytes(load.loader.stats()) > 0
    assert load.job.delete_kept() == row["kept_bytes"]
    after = load.job.section()
    assert after["kept_bytes"] == 0 and after["loaded"] and after["version"] == load.old and _tables(load) == before
    assert not list(load.data.glob("*.tar.*"))


def _archive_of(node, change):  # noqa: F811
    """The update's core archive, `change`d: {member: its lines}."""
    path = Path(mb._dump_path("mbdump", NEW))
    with tarfile.open(path) as tar:
        members = {m.name: tar.extractfile(m).read().splitlines(True) for m in tar}
    change(members)
    with tarfile.open(path, "w:bz2") as tar:
        for name, lines in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(b"".join(lines))
            tar.addfile(info, io.BytesIO(b"".join(lines)))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _of_the_next_schema(members):
    members["SCHEMA_SEQUENCE"] = [b"%d\n" % (mb.SCHEMA_SEQUENCE + 1)]


def _old_stands(node):  # noqa: F811
    """The older version, whole and served as ever: no load of it is on record."""
    assert mb.load_cut() is None and node.indexes() == node.whole and mb.stats()["loaded"]
    for table in ("mb_area", "mb_artist"):
        assert node.one(f"SELECT array_agg(DISTINCT right(name, 15)) FROM {table}") == [OLD]
    return True


@pytest.mark.parametrize("how", ["lbzip2", "python"])
def test_a_schema_we_do_not_know_is_seen_before_the_first_table_changes_place(node, job, monkeypatch, how):  # noqa: F811
    """Seen as the fifth table was copied, the four before it were of the new version, and the node served no
    slice of a catalogue of two until its next Sautium (B-669 a)."""
    if how == "python":
        monkeypatch.setattr(mb, "_decompressor", lambda: None)
    elif mb._decompressor() is None:
        pytest.skip("no unpacker here but Python's")
    sums = node.publish(NEW)

    def wider(members):
        _of_the_next_schema(members)
        members["mbdump/artist"] = [line.rstrip(b"\n") + b"\tnew\n" for line in members["mbdump/artist"]]
    sums["mbdump"] = _archive_of(node, wider)
    _mirror(monkeypatch, NEW, sums)
    monkeypatch.setattr(dump_common, "SAUTIUM", "0.3.23")
    placed, change_place = [], mb.change_place
    monkeypatch.setattr(mb, "change_place", lambda *a: placed.append(a) or change_place(*a))
    job.start()
    assert _ended(job) and job.state["error"] == "The newest one needs a newer Sautium"
    assert not placed and _old_stands(node) and _night(node, job, "musicbrainz", after=24) == "needs_newer"
    row = job.section()
    assert row["loaded"] and not row["cut"] and row["needs_newer"] and row["kept_bytes"]
    job.finish_cut()
    assert not job.state["running"]

    # The Sautium that knows its columns finds it on the disk at its start, and fetches nothing again
    monkeypatch.setattr(dump_common, "SAUTIUM", "99.0.0")
    node.cur.execute("ALTER TABLE mb_artist ADD COLUMN new text")
    try:
        job.finish_cut()
        assert _ended(job) and job.state["error"] is None and mb.loaded_version() == NEW and len(placed) == 3
    finally:
        node.cur.execute("ALTER TABLE mb_artist DROP COLUMN new")


@pytest.mark.parametrize("named", ["ours", "another", "none"])
def test_an_archive_of_the_schema_we_know_is_not_unpacked_twice(node, job, monkeypatch, named):  # noqa: F811
    sums = node.publish(NEW)
    sums["mbdump"] = _archive_of(node, {"ours": lambda members: None, "another": _of_the_next_schema,
                                        "none": lambda members: members.pop("SCHEMA_SEQUENCE")}[named])
    _mirror(monkeypatch, NEW, sums)
    seen, known = [], mb.known_columns
    monkeypatch.setattr(mb, "known_columns", lambda row, columns: seen.append(columns) or known(row, columns))
    job.start()
    assert _ended(job) and job.state["error"] is None and mb.loaded_version() == NEW
    assert len(seen) == (0 if named == "ours" else 2)       # the core archive's two tables; the other is of ours


@pytest.mark.parametrize("bad", ["a member missing", "a broken stream"])
def test_an_archive_found_bad_as_it_is_looked_at_touches_no_table(node, job, monkeypatch, bad):  # noqa: F811
    """Found so in the load, it leaves a catalogue of two versions."""
    sums = node.publish(NEW)

    def spoiled(members):
        _of_the_next_schema(members)
        if bad == "a member missing":
            del members["mbdump/artist"]
    sums["mbdump"] = _archive_of(node, spoiled)
    path = Path(mb._dump_path("mbdump", NEW))
    if bad == "a broken stream":
        path.write_bytes(path.read_bytes()[:-30])
        sums["mbdump"] = hashlib.sha256(path.read_bytes()).hexdigest()
    _mirror(monkeypatch, NEW, sums)
    for kept in (True, False):                                      # a second try, then it is refused
        job.start()
        assert _ended(job) and job.state["error"] and _old_stands(node) and path.exists() is kept


def test_a_look_is_cancelled_as_a_download_is(node, job, monkeypatch):  # noqa: F811
    sums = node.publish(NEW)
    sums["mbdump"] = _archive_of(node, _of_the_next_schema)
    _mirror(monkeypatch, NEW, sums)
    known = mb.known_columns
    monkeypatch.setattr(mb, "known_columns", lambda *a: job.cancel() and known(*a))
    job.start()
    assert _ended(job) and job.state["error"] is None
    row = job.section()
    assert row["stopped"] and not row["load_cut"] and row["kept_bytes"] and _old_stands(node)
