"""A person's Cancel over the real loaders (B-667): wherever it comes, the
tables in use are each whole, of one version, with every index they had, the
node takes nothing up by itself, and the next Download finishes it. And the
columns of a new version are looked at before any table changes place (B-669).

The loaders, their archives of a few rows and the model of a disk are those of
tests/test_dump_cut_room_db.py; no mirror is asked."""

import hashlib
import io
import tarfile
import threading
import time
import types
from contextlib import contextmanager
from pathlib import Path

import psycopg2.extensions
import psycopg2.extras
import pytest

from tests import test_mb_cut_load_db as cut_db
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


class Statements:
    """A person's Cancel behind the `cut`th statement of the load's own thread, or the first that reads so: what it ends
    is found so by the next one, as if it had come with that."""

    def __init__(self, job, monkeypatch):  # noqa: F811
        import db_pool
        self.job, self.made, self.ended, here, end = job, [], [], self, db_pool.end_session

        def counted(base):
            class Counted(base):
                def execute(self, sql, params=None):
                    return here.make(self, sql, lambda: super(Counted, self).execute(sql, params))

                def copy_expert(self, sql, file, *size):
                    return here.make(self, sql, lambda: super(Counted, self).copy_expert(sql, file, *size))
            return Counted
        monkeypatch.setattr(db_pool, "end_session", lambda pid: self.ended.append(pid) or end(pid))
        monkeypatch.setattr(psycopg2.extras, "RealDictCursor", counted(psycopg2.extras.RealDictCursor))
        db_pool._pool._kwargs["cursor_factory"] = counted(psycopg2.extensions.cursor)
        db_pool._pool._let_rest_go()

    def begin(self, cut=None):
        self.cut, self.said, self.session = cut, None, None
        self.made.clear()
        self.ended.clear()

    def make(self, cur, sql, run):
        if threading.current_thread().name != "dump-jobs":
            return run()
        self.made.append(" ".join(str(sql).split()))
        done = run()
        if self.session is None and self.cut in (len(self.made), self.made[-1]):
            self.session = cur.connection.info.backend_pid
            self.said = self.job.cancel()
        return done


@pytest.mark.parametrize("what", ["musicbrainz", "listenbrainz", "an added table"])
def test_a_cancel_behind_any_statement_leaves_every_table_whole(request, what, monkeypatch):
    """The holds are not the only places a Cancel comes to: it ends the load's session amid a table, and is taken as the
    server commits its change of place. One table of MusicBrainz's; one added since, into a catalogue that is whole;
    and both of the statistics."""
    monkeypatch.setattr(cut_db, "ROWS", 3)
    f, added = request.getfixturevalue("listenbrainz" if what == "listenbrainz" else "musicbrainz"), what == "an added table"
    monkeypatch.setattr("ml_stack.to_write", lambda: 0)
    monkeypatch.setattr(f.loader, "disk_budget", lambda: {"can_fit": True, "required_gb": 1, "free_gb": 10})
    store = {}
    job = dump_job.DumpJob(f.family, f.loader.__name__, f.family, read=store.get, write=store.__setitem__,  # noqa: F811
                           notify=lambda: None)
    f.publish(f.old)
    f.loader.download_and_load(force=True)
    whole, _ = _tables(f)
    made, version = Statements(job, monkeypatch), f.old

    def begins(cut=None):
        """An update of the version the one before left, or the table added since."""
        nonlocal version
        if added:
            f.node.cur.execute("TRUNCATE mb_tag")
            f.node.cur.execute("ANALYZE mb_tag")
        else:
            version = f"20261215-{cut or 0:06}"
        f.publish(version)
        made.begin(cut)
        job.start()
        assert _ended(job) and job.state["error"] is None and not job.state["cancelling"], (cut, job.state)
    begins()
    cuts = list(enumerate(made.made, 1))
    if what == "musicbrainz":           # not the ten indexes of the second table, nor the third
        second = next(n for n, sql in cuts if "mb_artist_loading" in sql)
        cuts = cuts[:second] + cuts[max(n for n, sql in cuts if sql.startswith("ANALYZE")) - 1:]
    seen = set()
    for cut, sql in cuts:
        begins(cut)
        row, (indexes, versions) = job.section(), _tables(f)
        at = (cut, sql, made.said, versions, row)
        assert indexes == whole and not f.loader.to_mend() and not f.loader.working_bytes(), at
        assert all(v and len(v) == 1 for v in versions.values()), at
        # It ended the session it was to end or none, not one that serves somebody else by then
        assert made.ended in ([], [made.session]), at
        assert until(lambda: not f.node.one("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"), 5), at
        assert row["stopped"] is bool(made.said), at
        came = [t for t, v in versions.items() if v == [version]]
        if what == "listenbrainz":
            assert not (made.said and came), at
        else:
            assert row["load_cut"] is bool(made.said and came and not added), at
            assert row["missing_tables"] == ["mb_tag"] * bool(made.said and added), at
        seen.add("loading" if row["load_cut"] else "download" if made.said else "loaded")
        if made.said:
            made.begin()
            job.start()
            assert _ended(job) and job.state["error"] is None, (at, job.state)
        assert f.loader.loaded_version() == version and _tables(f)[0] == whole, at
        assert not f.loader.stats()["cut"] and not f.loader.stats().get("missing_tables"), at
    assert seen == {"download", "loaded"} | (set() if added else {"loading"}), seen


def test_the_lock_of_a_load_goes_with_it_though_the_cancel_did_not_end_its_session(node, job, monkeypatch):  # noqa: F811
    """Their word is heard as the load gets its lock, before who pressed comes to end the wait for it. The session lives
    on in the pool: with the lock kept, no load begins until the node's end, and no slice is served."""
    from desktop.p2p import load_meter
    node.cur.execute("TRUNCATE mb_tag")
    node.cur.execute("ANALYZE mb_tag")
    _mirror(monkeypatch, OLD, node.publish(OLD))
    heard, who = threading.Event(), threading.Thread(target=job.cancel)
    monkeypatch.setattr(load_meter.listening, "interrupt", lambda: heard.wait(30))

    def press():
        who.start()
        assert until(lambda: job.in_hand.cancelled)
    made = Statements(types.SimpleNamespace(cancel=press), monkeypatch)
    made.begin("SELECT pg_advisory_lock(%s)")
    job.start()
    try:
        assert _ended(job) and made.session and not made.ended and job.state["error"] is None, job.state
        assert not node.one("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'")
    finally:
        heard.set()
        who.join(30)
    assert not made.ended and job.section()["stopped"] and mb.missing_tables() == ["mb_tag"]


def test_a_session_found_ended_as_its_lock_is_let_go_is_the_cancels_doing(node):  # noqa: F811
    """No statement stood between: the driver holds it for open until the next, which was the unlock, and its error took
    the place of the Cancel's."""
    class Ends(dump_common.Hold):
        @contextmanager
        def ended_by(self, end):
            yield
            end()
            raise dump_common.Cancelled()
    with pytest.raises(dump_common.Cancelled):
        with dump_common.load_lock(mb.MB_LOAD_LOCK_KEY, Ends()) as take:
            take()
    assert until(lambda: not node.one("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"), 5)


def test_who_offers_the_catalogue_hears_that_it_is_whole_again(node, job, monkeypatch):  # noqa: F811
    """The peers' surface and the DHT keep what they read as the load ran, that there is none to offer."""
    from desktop.p2p import mb_slice_queries
    monkeypatch.setattr(mb_slice_queries, "_WIRE_TABLES_POPULATED_SQL", "SELECT true")
    _mirror(monkeypatch, NEW, node.publish(NEW))
    made, offered = Statements(job, monkeypatch), []
    monkeypatch.setattr(job, "_notify", lambda: offered.append(mb_slice_queries.local_dump_available(node.conn)))
    node.cur.execute("LISTEN sautium_mb_dump")
    made.begin("COPY mb_area_loading FROM STDIN WITH (FREEZE)")
    job.start()
    assert _ended(job) and _old_stands(node) and job.section()["stopped"]
    assert None in offered                                          # read by who was told of nothing after it
    node.conn.poll()
    assert [n.channel for n in node.conn.notifies] == ["sautium_mb_dump"]
    assert mb_slice_queries.local_dump_available(node.conn) == OLD


@pytest.mark.parametrize("comes, stops", [("COPY mb_tag_loading FROM STDIN WITH (FREEZE)", True), ("DROP TABLE mb_tag", True),
                                          ("CREATE INDEX idx_mb_tag_id ON public.mb_tag USING btree (id)", False),
                                          ("ANALYZE mb_tag", False)],
                         ids=["at its rows", "at its change of place", "at its index", "as it is measured"])
@pytest.mark.parametrize("added", [True, False], ids=["an added table", "an update"])
def test_a_load_whose_last_table_is_in_place_is_done(node, job, monkeypatch, added, comes, stops):  # noqa: F811
    """The indexes of a table in use are built whatever is asked. Taken there, a Cancel left a whole catalogue under
    words of a stopped download, its archive on the disk, and the peers not told."""
    version = OLD if added else NEW
    if added:
        node.cur.execute("TRUNCATE mb_tag")
        node.cur.execute("ANALYZE mb_tag")
    _mirror(monkeypatch, version, node.publish(version))
    if added:                                                       # it is asked for the one archive its table is in
        Path(mb._dump_path("mbdump", version)).unlink()
    node.cur.execute("LISTEN sautium_mb_dump")
    made = Statements(job, monkeypatch)
    made.begin(comes)
    job.start()
    assert _ended(job) and made.session and job.state["error"] is None
    row = job.section()
    node.conn.poll()
    assert made.said is stops is row["stopped"] and node.indexes() == node.whole and not mb.to_mend()
    assert row["missing_tables"] == ["mb_tag"] * (stops and added) and row["load_cut"] is (stops and not added)
    assert bool(row["kept_bytes"]) is stops and (stops or node.conn.notifies)
    if stops:
        made.begin()
        job.start()
        assert _ended(job) and job.state["error"] is None
    assert mb.loaded_version() == version and mb.load_cut() is None and not mb.missing_tables()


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
    """A text of five million rows on a slow disk: nobody reads what it fills."""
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
    assert not list(load.data.glob("*.tar*"))


def test_a_first_load_of_the_statistics_that_was_stopped_is_a_kept_download(listenbrainz, monkeypatch):  # noqa: F811
    """What stands in the tables came from other nodes, and no load has touched it: Delete statistics emptied it."""
    monkeypatch.setattr("ml_stack.to_write", lambda: 0)
    monkeypatch.setattr(lb, "disk_budget", lambda: {"can_fit": True, "required_gb": 1, "free_gb": 10})
    f, store = listenbrainz, {}
    job = dump_job.DumpJob("listenbrainz", "lb_dump_load", "listenbrainz", read=store.get,  # noqa: F811
                           write=store.__setitem__, notify=lambda: None)
    f.empty()
    f.node.cur.execute("INSERT INTO lb_recording VALUES (gen_random_uuid(), 7, 3, '{}', %s)", (f.old,))
    f.publish(f.new)
    made = Statements(job, monkeypatch)
    made.begin("COPY lb_recording_new (recording_mbid, listen_count, user_count, artist_mbids) FROM STDIN (FREEZE)")
    job.start()
    assert _ended(job) and job.state["error"] is None
    row = job.section()
    assert row["stopped"] and row["load_cut"] and not row["loaded"] and row["kept_bytes"] == row["cut_bytes"] > 0
    assert job.delete_kept() == row["kept_bytes"] and not list(f.data.glob("*.tar*"))
    row = job.section()
    assert row["stopped"] and not row["cut"] and not row["load_cut"] and lb.load_cut() is None
    assert f.node.one("SELECT sum(listen_count) FROM lb_recording") == 7
    f.publish(f.new)
    job.start()
    assert _ended(job) and job.state["error"] is None and lb.loaded_version() == f.new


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
