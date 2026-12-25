"""A load of the MusicBrainz database cut in the middle — the machine
switched off, the launcher closed — is finished at the next start (H5 of
PRECHECK-1): the table that was being loaded had lost its indexes, the page
said "loaded" with the old version, and nothing repaired it.

The real loader over a database of the test's own and archives of a few rows;
no mirror is asked: what asks one fails the test."""

import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import time
import types
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import dump_common  # noqa: E402
import dump_job  # noqa: E402

mb = pytest.importorskip("mb_dump_load")

OLD, NEW, NEWER = "20261201-000000", "20261215-000000", "20261222-000000"
ROWS = 40


class Cut(BaseException):
    """The process's end, as the load sees it: nothing after it runs."""


def _artist(n, version):
    empty = "\t".join(["\\N"] * 6)
    return (f"{n}\t{uuid.uuid5(uuid.NAMESPACE_OID, str(n))}\tArtist {n} of {version}\tArtist {n}\t{empty}"
            "\t1\t\\N\t\\N\t\t0\t\\N\tf\t\\N\t\\N\n")


def _archive(folder, version, archive):
    members = {"mbdump": {"area": f"1\t{uuid.uuid4()}\tKyiv of {version}\t1\t0\t\\N" + "\t\\N" * 6 + "\tf\t\n",
                          "artist": "".join(_artist(n, version) for n in range(1, ROWS + 1))},
               "mbdump-derived": {"tag": "1\trock\t5\n"}}[archive]
    path = folder / f"{archive}-{version}.tar.bz2"
    with tarfile.open(path, "w:bz2") as tar:
        for name, text in members.items():
            info = tarfile.TarInfo(f"mbdump/{name}")
            info.size = len(text.encode())
            tar.addfile(info, io.BytesIO(text.encode()))
    return path


@pytest.fixture
def node(scratch_dsn, tmp_path, monkeypatch):
    """A node holding version OLD, whose update to NEW is on the disk."""
    import db_pool
    import psycopg2
    import psycopg2.pool
    pool = psycopg2.pool.ThreadedConnectionPool(1, 6, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(mb, "_DATA", str(tmp_path))
    monkeypatch.setattr(mb, "VERSION_PATH", str(tmp_path / "VERSION"))
    monkeypatch.setattr(mb, "TABLES", [("mb_area", "area"), ("mb_artist", "artist"), ("mb_tag", "tag")])

    def asked(*a, **k):
        raise AssertionError("the mirror was asked")
    monkeypatch.setattr(mb, "latest_version", lambda: None)
    monkeypatch.setattr(mb, "expected_sha256", asked)
    monkeypatch.setattr(mb, "download_resumable", asked)
    # What follows a whole load is not this test's
    monkeypatch.setattr(mb, "_rename_composers", lambda why: None)
    for name in ("canon.genres.refresh_album_mb_genres", "mb_answers.ask_genre_list", "artist_photo.recheck"):
        monkeypatch.setattr(name, lambda *a: None)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    n = types.SimpleNamespace(cur=conn.cursor(), conn=conn, data=tmp_path)
    n.cur.execute("DELETE FROM user_settings WHERE key LIKE 'musicbrainz.%'")
    n.cur.execute("TRUNCATE mb_area, mb_artist, mb_tag")

    def one(sql, *params):
        n.cur.execute(sql, params)
        return n.cur.fetchone()[0]
    n.one = one
    n.indexes = lambda: {t: n.one("SELECT array_agg(indexname::text ORDER BY indexname) FROM pg_indexes "
                                  "WHERE tablename = %s", t) for t, _ in mb.TABLES}
    n.whole = n.indexes()

    def publish(version):
        archives = {a: _archive(tmp_path, version, a) for a in mb._archives()}
        return {a: hashlib.sha256(p.read_bytes()).hexdigest() for a, p in archives.items()}
    n.publish = publish

    def cut_at(table, built=1, version=NEW):
        """The machine goes off once `built` of `table`'s indexes stand."""
        real = dump_common.rebuild_indexes

        def rebuild(conn, ddl, on_frac, *hold):
            if any(f"ON {table} " in d or f"ON public.{table} " in d or f"TABLE {table} " in d
                   for d in ddl.values()):
                real(conn, dict(list(ddl.items())[:built]), on_frac, *hold)
                raise Cut()
            real(conn, ddl, on_frac, *hold)
        with monkeypatch.context() as m:
            m.setattr(mb, "rebuild_indexes", rebuild)
            m.setattr(mb, "latest_version", lambda: version)
            sums = publish(version)
            m.setattr(mb, "expected_sha256", lambda _v, archive: sums[archive])
            m.setattr(mb, "download_resumable", lambda *a, **k: None)      # whole on the disk
            with pytest.raises(Cut):
                mb.download_and_load()
    n.cut_at = cut_at

    # Loaded: OLD
    sums = publish(OLD)
    with monkeypatch.context() as m:
        m.setattr(mb, "latest_version", lambda: OLD)
        m.setattr(mb, "expected_sha256", lambda version, archive: sums[archive])
        m.setattr(mb, "download_resumable", lambda *a, **k: None)
        mb.download_and_load()
    assert mb.stats()["loaded"] and not mb.stats()["cut"] and mb.loaded_version() == OLD
    assert not list(tmp_path.glob("*.tar.bz2"))
    try:
        yield n
    finally:
        conn.close()
        pool.closeall()


@pytest.fixture
def job(node, monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    monkeypatch.setattr("ml_stack.to_write", lambda: 0)
    monkeypatch.setattr(mb, "disk_budget", lambda: {"can_fit": True, "required_gb": 1, "free_gb": 10})
    store = {}
    j = dump_job.DumpJob("musicbrainz", "mb_dump_load", "musicbrainz", read=store.get,
                         write=store.__setitem__, notify=lambda: None,
                         pre_load=settings_router._mb_pre_load)
    return j


def _ended(job, seconds=30.0):
    deadline = time.monotonic() + seconds
    while job.state["running"] and time.monotonic() < deadline:
        time.sleep(0.02)
    return not job.state["running"]


def _frozen(node) -> bool:
    """Every page of every table the loader made is frozen (COPY … WITH (FREEZE)): what the index build
    after it marks on a page goes into the log, the page whole."""
    node.cur.execute("SELECT relname, relpages, relallfrozen FROM pg_class WHERE oid = ANY(%s::regclass[])",
                     [t for t, _ in mb.TABLES])
    rows = node.cur.fetchall()
    assert len(rows) == 3 and all(pages > 0 for _, pages, _ in rows)
    return all(pages == frozen for _, pages, frozen in rows)


def test_a_cut_load_is_finished_at_the_next_start_with_no_network(node, job):
    assert _frozen(node)                                        # the first load's, over empty tables
    node.cut_at("mb_artist")
    assert len(node.indexes()["mb_artist"]) < len(node.whole["mb_artist"])
    assert mb.stats()["cut"] and mb.stats()["loaded"]

    job.finish_cut()

    assert _ended(job) and job.state["error"] is None and job.state["finishes_cut"]
    assert node.indexes() == node.whole
    assert node.one("SELECT count(*) FROM mb_artist WHERE name LIKE %s", f"%of {NEW}") == ROWS
    assert mb.loaded_version() == NEW and not mb.stats()["cut"] and _frozen(node)
    assert not list(node.data.glob("*.tar.bz2")) and not list(node.data.glob("indexes_*"))
    # and the next start finds nothing to do
    job.finish_cut()
    assert not job.state["running"]


def test_a_whole_catalogue_has_nothing_to_finish(node, job):
    job.finish_cut()
    assert not job.state["running"] and job.state["phase"] == ""


def test_the_lost_indexes_are_built_before_the_job_waits_or_is_refused_its_disk(node, job, monkeypatch):
    """The quiet hours begin with the load under way: a wait would leave the
    table read whole at each lookup until the morning. Nor does a full disk
    keep them from it."""
    from desktop.p2p import load_meter
    node.cut_at("mb_artist")
    seen = []

    def hold(**kw):
        seen.append(node.indexes() == node.whole)
        return False
    monkeypatch.setattr(load_meter.listening, "hold", hold)
    job.finish_cut()
    assert _ended(job) and seen[0] is True

    node.cut_at("mb_artist", version=NEWER)
    monkeypatch.setattr(mb, "disk_budget", lambda: {"can_fit": False, "required_gb": 20, "free_gb": 3})
    job.finish_cut()
    assert _ended(job) and "insufficient disk" in job.state["error"]
    assert node.indexes() == node.whole
    section = job.section()
    assert section["cut"] and section["loaded"]            # and the row says it is not finished


def test_a_catalogue_of_two_versions_is_signed_for_nobody(node, job, monkeypatch):
    from desktop.p2p import mb_slice_queries
    monkeypatch.setattr(mb_slice_queries, "_WIRE_TABLES_POPULATED_SQL", "SELECT true")
    assert mb_slice_queries.local_dump_available(node.conn) == OLD
    node.cut_at("mb_artist")
    assert mb_slice_queries.local_dump_available(node.conn) is None
    assert mb_slice_queries.dump_held(node.conn) == OLD          # it asks no peer meanwhile
    job.finish_cut()
    assert _ended(job)
    assert mb_slice_queries.local_dump_available(node.conn) == NEW


def test_a_cut_load_whose_archive_is_gone_takes_the_newest_version(node, job, monkeypatch):
    node.cut_at("mb_tag", built=0)
    (node.data / f"mbdump-{NEW}.tar.bz2").unlink()
    sums = node.publish(NEWER)
    monkeypatch.setattr(mb, "latest_version", lambda: NEWER)
    monkeypatch.setattr(mb, "expected_sha256", lambda version, archive: sums[archive])
    monkeypatch.setattr(mb, "download_resumable", lambda *a, **k: None)
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None
    assert mb.loaded_version() == NEWER and node.indexes() == node.whole
    assert not list(node.data.glob("*.tar.bz2"))               # the other version's is gone too


def test_an_archive_the_power_cut_spoiled_is_not_loaded(node, job):
    node.cut_at("mb_artist")
    spoiled = node.data / f"mbdump-{NEW}.tar.bz2"
    spoiled.write_bytes(spoiled.read_bytes()[:-20])
    job.finish_cut()
    assert _ended(job) and "checksum mismatch" in job.state["error"]
    assert not spoiled.exists() and mb.stats()["cut"]          # the next one fetches it


def test_a_first_load_that_was_cut_is_finished_too(node, job):
    node.cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")
    node.cur.execute("TRUNCATE mb_area, mb_artist, mb_tag")
    node.cut_at("mb_artist")
    assert not mb.stats()["loaded"]
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and mb.stats()["loaded"] and _frozen(node)


def test_a_cut_load_of_before_the_record_is_told_by_its_lost_indexes(node, job, monkeypatch):
    node.cut_at("mb_artist")
    node.cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.load_under_way'")
    job.finish_cut()
    assert _ended(job)
    assert node.indexes() == node.whole
    assert "could not reach" in job.state["error"]             # it asked for the newest version


def test_the_definitions_are_kept_whole_or_not_at_all(node, tmp_path):
    """A file a power cut left empty says nothing, and stops no load."""
    saved = Path(mb._saved_ddl_path("mbdump"))
    saved.write_text("")
    assert not mb.cut_short()
    ddl = dump_common.collect_index_ddl(node.conn, ["mb_artist"], str(saved))
    assert json.loads(saved.read_text()) == ddl and len(ddl["mb_artist"]) == len(node.whole["mb_artist"])


def _keys(node):
    return node.one("SELECT array_agg(conrelid::regclass || ' ' || conname || ' ' || pg_get_constraintdef(oid) "
                    "ORDER BY 1) FROM pg_constraint WHERE contype IN ('p', 'u') AND conrelid = ANY(%s::regclass[])",
                    [t for t, _ in mb.TABLES])


def test_a_load_cut_before_the_change_of_place_leaves_the_old_table_whole(node, job, monkeypatch):
    """The new one stands beside it with its key: nothing the next start, a
    load after it or a backup's restore trips on."""
    keys = _keys(node)

    @contextmanager
    def cut(conn, progress_cb):
        raise Cut()
        yield
    with monkeypatch.context() as m:
        m.setattr(mb, "change_place", cut)
        node.cut_at("nothing")
    assert node.one("SELECT count(*) FROM pg_class WHERE relname IN ('mb_area_loading', 'mb_area_pkey_loading')") == 2
    assert node.indexes() == node.whole and _keys(node) == keys and not mb.indexes_lost()
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and mb.loaded_version() == NEW and _frozen(node)
    assert node.indexes() == node.whole and _keys(node) == keys
    assert node.one(r"SELECT count(*) FROM pg_class WHERE relname LIKE '%%\_loading%%'") == 0


def test_the_log_takes_no_loaded_table_whole(node, monkeypatch):
    """What disk_budget leaves out: the log's own growth. A page written since
    the last checkpoint is not logged again, so one falls between the COPY and
    the index build here, as several do in a load of gigabytes."""
    assert node.one("SHOW data_checksums") == "on"
    row = "\t".join(["{n}", "\\N", "Area {n}", "1", "0", *["\\N"] * 7, "f", "x" * 900]) + "\n"
    text = "".join(row.format(n=n) for n in range(20_000)).encode()
    with tarfile.open(node.data / f"mbdump-{NEW}.tar.bz2", "w:bz2") as tar:
        info = tarfile.TarInfo("mbdump/area")
        info.size = len(text)
        tar.addfile(info, io.BytesIO(text))
    before = []

    def build(*asked):
        if not before:
            node.cur.execute("CHECKPOINT")
            before.append(node.one("SELECT pg_current_wal_insert_lsn()"))
        return dump_common.rebuild_indexes(*asked)
    monkeypatch.setattr(mb, "rebuild_indexes", build)
    mb.stream_load("mbdump", NEW, tables=[("mb_area", "area")])
    logged = node.one("SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), %s)::bigint", before[0])
    table = node.one("SELECT pg_relation_size('mb_area')")
    assert table > 18_000_000 and logged < table / 4


@pytest.mark.parametrize("reads", ["a session", "pg_dump"])
def test_a_reader_from_before_the_load_sees_the_new_table_whole(node, scratch_dsn, reads):
    """Its snapshot is older than the rows, which are frozen: it never saw
    the old table, and the new one's name is given only to all of it. Not
    frozen, they were none to it: an empty table."""
    import psycopg2
    reader = psycopg2.connect(scratch_dsn)
    reader.set_session(isolation_level="REPEATABLE READ")
    try:
        with reader.cursor() as cur:
            cur.execute("SELECT pg_export_snapshot()")
            snapshot = cur.fetchone()[0]
            node.publish(NEW)
            mb.stream_load("mbdump", NEW)
            if reads == "a session":
                cur.execute("SELECT name FROM mb_artist")
                names = [name for name, in cur.fetchall()]
            else:
                dumped = subprocess.run(["pg_dump", "--data-only", "-t", "mb_artist", f"--snapshot={snapshot}",
                                         scratch_dsn], capture_output=True, text=True, check=True).stdout
                names = re.findall(r"Artist \d+ of [\d-]+", dumped)
        assert sorted(names) == sorted(f"Artist {n} of {NEW}" for n in range(1, ROWS + 1))
    finally:
        reader.close()


def test_a_reader_of_the_old_table_keeps_it_to_its_end(node, scratch_dsn):
    """It holds the table; the change of place waits for it."""
    import psycopg2
    reader = psycopg2.connect(scratch_dsn)
    reader.set_session(isolation_level="REPEATABLE READ")
    old = "SELECT count(*), count(*) FILTER (WHERE name LIKE %s) FROM mb_artist"
    node.publish(NEW)
    with ThreadPoolExecutor(1) as other, reader.cursor() as cur:
        try:
            cur.execute(old, (f"%of {OLD}",))
            assert cur.fetchone() == (ROWS, ROWS)
            load = other.submit(mb.stream_load, "mbdump", NEW)
            deadline = time.monotonic() + 30
            while (not node.one("SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                                reader.info.backend_pid) and time.monotonic() < deadline):
                time.sleep(0.02)
            cur.execute(old, (f"%of {OLD}",))
            assert cur.fetchone() == (ROWS, ROWS) and not load.done()
        finally:
            reader.close()
        load.result(30)
    assert node.one("SELECT count(*) FROM mb_artist WHERE name LIKE %s", f"%of {NEW}") == ROWS


@pytest.mark.parametrize("saved", ["ALTER TABLE mb_artist ADD CONSTRAINT mb_artist_pkey PRIMARY KEY (id)",
                                   "CREATE UNIQUE INDEX mb_artist_pkey ON public.mb_artist USING btree (id); ALTER "
                                   "TABLE mb_artist ADD CONSTRAINT mb_artist_pkey PRIMARY KEY USING INDEX mb_artist_pkey"],
                         ids=["0.3.20", "since 2026-12-24"])
@pytest.mark.parametrize("then", ["mended", "loaded"])
def test_a_key_an_older_release_left_out_comes_back_under_its_name(node, saved, then):
    """Its load put the table in place without the key and was cut there: the
    key's one definition is the saved file's, in that release's words."""
    keys, ddl = _keys(node), dump_common.live_index_ddl(node.conn, ["mb_artist"])
    ddl["mb_artist"]["mb_artist_pkey"] = saved
    Path(mb._saved_ddl_path("mbdump")).write_text(json.dumps(ddl))
    node.cur.execute("ALTER TABLE mb_artist DROP CONSTRAINT mb_artist_pkey")
    if then == "mended":
        mb.mend_indexes()
    else:
        node.publish(NEW)
        mb.stream_load("mbdump", NEW)
        assert node.one("SELECT count(*) FROM mb_artist WHERE name LIKE %s", f"%of {NEW}") == ROWS
    assert _keys(node) == keys and node.indexes() == node.whole


def test_deleting_a_half_loaded_catalogue_gives_its_tables_their_indexes_back(node, job):
    node.cut_at("mb_artist")
    spool = node.data / "spool_mb_l_artist_recording.tsv"        # 1.3 GB of text, parked at the cut
    spool.write_text("1\t2\n")
    mb.delete_dump()
    assert not spool.exists()
    assert node.indexes() == node.whole
    assert not mb.stats()["cut"] and not mb.stats()["loaded"] and not mb.cut_short()


def test_update_mends_a_failed_loads_indexes_where_the_disk_has_no_room_for_a_load(node, job, monkeypatch):
    """A load that failed in a process that lives on (the disk full as it
    built the indexes): Update was refused for its disk and mended nothing.
    Mended, it is refused as before."""
    node.cut_at("mb_artist")
    monkeypatch.setattr(mb, "disk_budget", lambda: {"can_fit": False, "required_gb": 20.0, "free_gb": 3.0,
                                                    "kept_gb": 0.0, "download_gb": 0.0})
    job.start()
    assert _ended(job) and node.indexes() == node.whole
    assert job.state["phase"] != "done" and "20.0" in job.state["error"]
    with pytest.raises(dump_job.InsufficientDisk):
        job.start()


# ── the disk ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("whole,held,needs", [
    (True, 21.5, 7.0), (True, 24.0, 7.0),
    (True, 19.0, 9.5),              # an older dump: what the new one is larger by, and the table twice
    # a first load, and one that was cut: its tables are replaced before the others come
    (False, 0.0, 21.5), (False, 3.0, 18.5), (False, 12.0, 9.5), (False, 18.0, 7.0)])
def test_an_update_asks_for_the_room_its_largest_table_takes_twice(monkeypatch, tmp_path, whole, held,
                                                                   needs):
    """H6: TRUNCATE and COPY share a transaction, and PostgreSQL keeps the
    old rows until it commits; a disk with 11 GB free was let in. A first
    load that was cut takes no more in the end than it would have uncut: with
    12 GB of it in, the disk it began on was refused its rest."""
    monkeypatch.setattr(mb, "_DATA", str(tmp_path))
    monkeypatch.setattr(mb, "disk_room", lambda folder: (100.0, 0.0))
    monkeypatch.setattr(mb, "stats", lambda: {"loaded": whole, "size_bytes": int(held * 1e9)})
    fixed = mb.ARCHIVE_GB + mb.SPOOL_GB + mb.MARGIN_GB
    assert mb.disk_budget()["required_gb"] == pytest.approx(fixed + needs, abs=0.11)


def test_the_cost_line_names_what_the_loader_asks_for():
    """Offline databases' line under MusicBrainz: the archive, the loaded
    tables, and the free space an update asks for (disk_budget, the tables
    held)."""
    js = (BACKEND / "static" / "app-shell.js").read_text(encoding="utf-8")
    cost = re.search(r"const DUMP_FAMILIES = \{\n    mb: \{.*?\n      cost: '([^']*)'", js, re.S).group(1)
    tables, archive, update = (float(x) for x in re.findall(r"~([\d.]+) GB", cost))
    assert tables == int(mb.TABLES_GB) and archive == mb.ARCHIVE_GB
    assert update == mb.ARCHIVE_GB + mb.SWAP_GB + mb.SPOOL_GB + mb.MARGIN_GB
    assert cost.endswith("A later update needs ~18 GB free while it runs.")
