"""A load of the MusicBrainz database cut in the middle — the machine
switched off, the launcher closed — is finished at the next start (H5 of
PRECHECK-1): the table that was being loaded had lost its indexes, the page
said "loaded" with the old version, and nothing repaired it.

The real loader over a database of the test's own and archives of a few rows;
no mirror is asked: what asks one fails the test."""

import hashlib
import importlib
import io
import json
import math
import os
import subprocess
import sys
import tarfile
import threading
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
from desktop import dump_sizes  # noqa: E402

mb = pytest.importorskip("mb_dump_load")

OLD, NEW, NEWER = "20261201-000000", "20261215-000000", "20261222-000000"
ROWS = 40


class Cut(BaseException):
    """The process's end, as the load sees it: nothing after it runs."""


class ByHand:
    """A load by hand beside the node: a thread for its process, standing at `place`, a function it comes to."""

    def __init__(self, monkeypatch, loader, place):
        module, name = place.rsplit(".", 1)
        real, here, self.go = getattr(importlib.import_module(module), name), threading.Event(), threading.Event()

        def stands(*a, **k):
            here.set()
            assert self.go.wait(30)
            return real(*a, **k)
        monkeypatch.setattr(place, stands)
        self.load = ThreadPoolExecutor(1).submit(loader.download_and_load)
        assert here.wait(30), self.load

    def ends_beside(self, job, node):
        """The node's job comes to the load's lock, and then the load ends."""
        waits = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        deadline = time.monotonic() + 30
        while not node.one(waits) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert node.one(waits), job.state
        self.go.set()
        assert self.load.result(30)["loaded"] and _ended(job)


def _artist(n, version):
    empty = "\t".join(["\\N"] * 6)
    return (f"{n}\t{uuid.uuid5(uuid.NAMESPACE_OID, str(n))}\tArtist {n} of {version}\tArtist {n}\t{empty}"
            "\t1\t\\N\t\\N\t\t0\t\\N\tf\t\\N\t\\N\n")


def _archive(folder, version, archive):
    members = {"mbdump": {"area": f"1\t{uuid.uuid4()}\tKyiv of {version}\t1\t0\t\\N" + "\t\\N" * 6 + "\tf\t\n",
                          "artist": "".join(_artist(n, version) for n in range(1, ROWS + 1))},
               "mbdump-derived": {"tag": "1\trock\t5\n"}}[archive]
    path = folder / f"{archive}-{version}.tar.bz2"
    files = {"SCHEMA_SEQUENCE": f"{mb.SCHEMA_SEQUENCE}\n", **{f"mbdump/{name}": text for name, text in members.items()}}
    with tarfile.open(path, "w:bz2") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            tar.addfile(info, io.BytesIO(text.encode()))
    return path


@pytest.fixture
def node(scratch_dsn, tmp_path, monkeypatch):
    """A node holding version OLD, whose update to NEW is on the disk."""
    import db_pool
    import psycopg2
    pool = db_pool.WaitedPool(1, 6, dsn=scratch_dsn)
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
    monkeypatch.setattr("ml_stack.to_write", lambda: 0)
    monkeypatch.setattr(mb, "disk_budget", lambda: {"can_fit": True, "required_gb": 1, "free_gb": 10})
    store = {}
    j = dump_job.DumpJob("musicbrainz", "mb_dump_load", "musicbrainz", read=store.get,
                         write=store.__setitem__, notify=lambda: None)
    return j


def _ended(job, seconds=30.0):
    deadline = time.monotonic() + seconds
    while job.state["running"] and time.monotonic() < deadline:
        time.sleep(0.02)
    return not job.state["running"]


def _mirror(monkeypatch, version, sums):
    """The mirror's newest, its archives on the disk already."""
    monkeypatch.setattr(mb, "latest_version", lambda: version)
    monkeypatch.setattr(mb, "expected_sha256", lambda _version, archive: sums[archive])
    monkeypatch.setattr(mb, "download_resumable", lambda *a, **k: None)


def _failed(node, kept):
    return node.one("SELECT max(value ->> 'version') FROM user_settings WHERE key LIKE '%%.dump_refused' "
                    "AND (value ->> 'kept')::boolean = %s", kept)


def _refused(node):
    return _failed(node, kept=False)


def _night(node, job, prefix, after=0):
    """The night's check over the loader's own record, its window's end `after` hours from now."""
    value = node.one("SELECT max(value::text) FROM user_settings WHERE key = %s", f"{prefix}.dump_refused")
    job._write(f"{prefix}.dump_refused", json.loads(value))
    queued = job.nightly_check(time.time() + after * 3600)
    return queued or job._read(f"{prefix}.last_check")["outcome"]


def _frozen(node) -> bool:
    """Every page of every table the loader made is frozen (COPY … WITH (FREEZE)): what the index build
    after it marks on a page goes into the log, the page whole."""
    node.cur.execute("SELECT relname, relpages, relallfrozen FROM pg_class WHERE oid = ANY(%s::regclass[])",
                     ([t for t, _ in mb.TABLES],))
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
    assert _ended(job) and "Not enough room" in job.state["error"]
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


def _asked(job, by):
    """A person's Update, or the night's check: what finishes a load the start does not."""
    job.start() if by == "Update" else job.nightly_check(time.time() + 60)
    return _ended(job) and job.state["error"] is None


BY = pytest.mark.parametrize("by", ["Update", "the night"])


@BY
@pytest.mark.parametrize("newest", [NEWER, OLD], ids=["a newer one", "the one held"])
def test_a_cut_load_whose_archive_is_gone_is_finished_when_asked_for(node, job, monkeypatch, by, newest):
    """A start downloads nothing: 8 GB nobody had asked for that day, at each start until one ended well."""
    node.cut_at("mb_artist")
    (node.data / f"mbdump-{NEW}.tar.bz2").unlink()
    with monkeypatch.context() as m:
        m.setattr(mb, "latest_version", mb.expected_sha256)     # asked, it fails the test
        job.finish_cut()
        assert _ended(job) and job.state["error"] is None and node.indexes() == node.whole
        assert job.section()["cut"] and job.state["phase"] == "" and not job.state["finishes_cut"]
        job.finish_cut()
        assert not job.state["running"]                         # nor has the next start anything to do
    _mirror(monkeypatch, newest, node.publish(newest))
    assert _asked(job, by) and mb.loaded_version() == newest and not job.section()["cut"]
    assert node.one("SELECT count(*) FROM mb_artist WHERE name LIKE %s", f"%of {newest}") == ROWS
    assert not list(node.data.glob("*.tar.bz2"))                # the other version's is gone too


def test_a_start_downloads_nothing_for_a_table_an_older_load_left(node, job, monkeypatch):
    """The catalogue is whole, the automatic update off, the mirror has a newer one."""
    monkeypatch.setattr(mb, "latest_version", mb.expected_sha256)
    node.cur.execute("CREATE TABLE mb_artist_loading (n int)")
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and not mb.cut_short() and mb.loaded_version() == OLD


@pytest.mark.parametrize("asked", ["finish_cut", "start"], ids=["the node's start", "Update"])
@pytest.mark.parametrize("place", ["mb_dump_load.rebuild_indexes", "canon.genres.refresh_album_mb_genres"],
                         ids=["at a table", "past the last"])
def test_what_a_load_by_hand_loaded_meanwhile_is_not_loaded_again(node, job, monkeypatch, asked, place):
    """The node waited for its lock, then wrote its own record of a load, found the archives gone and failed: a
    whole catalogue was said to be cut, served to nobody, and fetched again at the next start."""
    sums, loads = node.publish(NEW), []
    monkeypatch.setattr(mb, "latest_version", lambda: NEW)
    monkeypatch.setattr(mb, "expected_sha256", lambda version, archive: sums[archive])
    monkeypatch.setattr(mb, "download_resumable", lambda *a, **k: None)
    monkeypatch.setattr(mb, "stream_load", lambda archive, *a, load=mb.stream_load, **k: (
        loads.append(archive), load(archive, *a, **k)))
    by_hand = ByHand(monkeypatch, mb, place)
    getattr(job, asked)()
    by_hand.ends_beside(job, node)
    assert job.state["error"] is None and loads == mb._archives()
    assert mb.loaded_version() == NEW and mb.load_cut() is None and not job.section()["cut"] and not mb.cut_short()
    assert node.indexes() == node.whole and not list(node.data.glob("*.tar.bz2"))


@pytest.mark.parametrize("bad", ["a member missing", "a row short", "a broken stream", "no archive"])
def test_a_bad_archive_is_removed_and_the_next_update_takes_the_newest(node, job, monkeypatch, bad):
    """Its checksum is the mirror's. Kept, it was the one each later Update and each start tried, a newer one or
    none, and nothing but Delete ended that. Seen as it is looked at, before the first table changes place, it
    leaves the older version whole; in its later rows, two versions."""
    cut = bad == "a row short"
    path = Path(mb._dump_path("mbdump-derived", NEW))
    sums = node.publish(NEW)
    if bad == "a broken stream":
        path.write_bytes(path.read_bytes()[:-30])
    elif bad == "no archive":
        path.write_text("<html>Not found</html>")
    else:
        with tarfile.open(path, "w:bz2") as tar:
            info, rows = tarfile.TarInfo("mbdump/" + ("tag" if bad == "a row short" else "tag_raw")), b"1\trock\t5\n2\tpop\n"
            info.size = len(rows)
            tar.addfile(info, io.BytesIO(rows))
    sums["mbdump-derived"] = hashlib.sha256(path.read_bytes()).hexdigest()
    _mirror(monkeypatch, NEW, sums)
    fetched = []
    monkeypatch.setattr(mb, "download_resumable", lambda *a, **k: fetched.append(a))
    job.start()
    # Its bytes are the mirror's: it is given a second try, not this night's again
    assert _ended(job) and job.state["error"] and path.exists() and _failed(node, kept=True) == NEW
    assert len(fetched) == 2 and _refused(node) is None and job.section()["cut"] is cut
    assert _night(node, job, "musicbrainz", after=4) == "refused" and not job.state["running"]
    assert _night(node, job, "musicbrainz", after=24) is True
    assert _ended(job) and job.state["error"] and not path.exists() and _refused(node) == NEW
    assert mb.stats()["cut"] is cut and node.indexes() == node.whole
    assert node.one("SELECT array_agg(DISTINCT right(name, 15)) FROM mb_area") == [NEW if cut else OLD]
    assert _night(node, job, "musicbrainz", after=48) == "refused"   # nor is it fetched anew each night
    # With no load on record the mirror was asked for what the two archives lack, which is nothing
    assert len(fetched) == (2 if cut else 4) and not job.state["running"]

    _mirror(monkeypatch, NEWER, node.publish(NEWER))
    job.start()
    assert _ended(job) and job.state["error"] is None and mb.loaded_version() == NEWER
    assert not mb.stats()["cut"] and _refused(node) is None and not list(node.data.glob("*.tar.bz2"))


@pytest.mark.parametrize("columns", [1, -1], ids=["a column more", "a column fewer"])
def test_a_schema_newer_than_ours_waits_for_a_newer_sautium(node, job, monkeypatch, columns):
    """A column MusicBrainz added read as a bad archive: 8 GB fetched and thrown away with each version after it.
    Here under the number of the schema we know, so nothing sees it before its table is copied
    (tests/test_dump_cancel_db.py has the look at the columns)."""
    sums, fetched = node.publish(NEW), []
    path = Path(mb._dump_path("mbdump", NEW))
    with tarfile.open(path) as tar:
        rows = {m.name: tar.extractfile(m).read().splitlines() for m in tar}
    rows["mbdump/area"] = [row + b"\tnew" if columns > 0 else row.rsplit(b"\t", 1)[0] for row in rows["mbdump/area"]]
    with tarfile.open(path, "w:bz2") as tar:
        for name, lines in rows.items():
            info, text = tarfile.TarInfo(name), b"\n".join(lines) + b"\n"
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))
    _mirror(monkeypatch, NEW, {**sums, "mbdump": hashlib.sha256(path.read_bytes()).hexdigest()})
    monkeypatch.setattr(mb, "download_resumable", lambda *a, **k: fetched.append(a))
    monkeypatch.setattr(mb.dump_common, "SAUTIUM", "0.3.22", raising=False)
    job.start()
    assert _ended(job) and job.state["error"] == "The newest one needs a newer Sautium" and len(fetched) == 2

    read, load = [], mb.stream_load
    monkeypatch.setattr(mb, "stream_load", lambda *a, **k: read.append(a) or load(*a, **k))
    _mirror(monkeypatch, NEWER, {})                                 # the next version has it too
    monkeypatch.setattr(mb, "download_resumable", lambda *a, **k: fetched.append(a))
    for hours in (4, 24, 240):
        assert _night(node, job, "musicbrainz", after=hours) == "needs_newer"
    job.finish_cut()
    assert not job.state["running"]                                 # nor does each start load it again
    job.start()
    assert _ended(job) and job.state["error"] == "The newest one needs a newer Sautium"
    row = job.section()
    assert row["needs_newer"] and row["loaded"] and node.one("SELECT count(*) FROM mb_area WHERE name LIKE %s", f"%{OLD}")
    assert not read and len(fetched) == 2 and len(list(node.data.glob("*.tar.bz2"))) == 2

    monkeypatch.setattr(mb.dump_common, "SAUTIUM", "0.3.23", raising=False)
    node.cur.execute("ALTER TABLE mb_area " + ("ADD COLUMN new text" if columns > 0 else "DROP COLUMN comment"))
    try:
        assert not job.section()["needs_newer"]
        job.finish_cut()                                            # it knows them, and has them on the disk
        assert _ended(job) and job.state["error"] is None and mb.loaded_version() == NEW and len(fetched) == 2
        assert _failed(node, kept=True) is None and not list(node.data.glob("*.tar.bz2"))
    finally:
        node.cur.execute("ALTER TABLE mb_area " + ("DROP COLUMN new" if columns > 0
                                                   else "ADD COLUMN comment text"))


def test_a_newer_one_loaded_meanwhile_is_not_loaded_over(node, monkeypatch):
    """Another process of this database took MetaBrainz's newer one while this load waited for the lock."""
    older = "20250101-000000"
    assert older < OLD
    _mirror(monkeypatch, older, node.publish(older))
    monkeypatch.setattr(mb, "loaded_version", lambda: None)             # this one's own marker says nothing of it
    mb.download_and_load()
    assert node.one("SELECT value #>> '{}' FROM user_settings WHERE key = 'musicbrainz.db_version'") == OLD
    assert not list(node.data.glob("*.tar.bz2"))


def test_a_checksum_that_never_matches_is_not_fetched_each_night(node, job, monkeypatch):
    """A file begun before may have been spoiled on this disk, so it is fetched whole once more, and the last word is
    MetaBrainz's own server's."""
    sums, fetched = node.publish(NEW), []
    core = Path(mb._dump_path("mbdump", NEW))
    whole = core.read_bytes()
    core.write_bytes(whole[:100])
    _mirror(monkeypatch, NEW, {**sums, "mbdump": "0" * 64})

    def fetch(url, path, *a, **k):
        fetched.append((url.startswith(mb._MIRROR), bool(k.get("behind")), os.path.exists(path)))
        Path(path).write_bytes(whole)
    monkeypatch.setattr(mb, "download_resumable", fetch)
    job.start()
    assert _ended(job) and "checksum mismatch" in job.state["error"] and not core.exists()
    assert fetched == [(True, True, True), (True, True, False), (False, False, False)] and _refused(node) == NEW
    assert _night(node, job, "musicbrainz", after=24) == "refused" and len(fetched) == 3 and mb.loaded_version() == OLD


@pytest.mark.parametrize("ends", ["kill -9 $$", "exit 1", "head -c 40 \"$1\"; exit 1"],
                         ids=["killed", "no memory", "part-way"])
def test_an_unpacker_that_ends_leaves_the_archive_to_pythons_own(node, job, monkeypatch, ends):
    """lbzip2 with no memory for its threads exits with 1: 8 GB went for it. Killed, it was tried anew at each start,
    killed at each."""
    _mirror(monkeypatch, NEW, node.publish(NEW))
    monkeypatch.setattr(mb, "_decompressor", lambda: ["/bin/sh", "-c", ends, "lbzip2"])
    job.start()
    assert _ended(job) and job.state["error"] is None and mb.loaded_version() == NEW
    assert _failed(node, kept=True) is None and node.indexes() == node.whole and not list(node.data.glob("*.tar.bz2"))


def test_the_second_pass_of_a_first_load_empties_what_the_first_brought(node, monkeypatch):
    """Beside it, the largest table would not fit on the disk that was asked for."""
    passes = []

    def load(archive, version, progress_cb, **kw):
        passes.append(kw)
        if len(passes) == 1:
            raise mb._UnpackerEnded("lbzip2 ended")
    monkeypatch.setattr(mb, "stream_load", load)
    mb._load_archive("mbdump", NEW, lambda update: None, first=True, anew=False, locked=True)
    assert passes == [{"anew": False, "locked": True}, {"anew": True, "locked": True, "in_process": True}]


@pytest.mark.parametrize("fault", ["the disk is full", "a statement of our own"])
def test_an_archive_that_did_nothing_wrong_is_kept(node, job, monkeypatch, fault):
    import psycopg2
    _mirror(monkeypatch, NEW, node.publish(NEW))
    with monkeypatch.context() as m:
        m.setattr(mb, "change_place", lambda *a: (_ for _ in ()).throw(
            psycopg2.errors.DiskFull() if fault == "the disk is full" else psycopg2.DataError()))
        job.start()
        assert _ended(job) and job.state["error"] is not None
    assert len(list(node.data.glob("*.tar.bz2"))) == 2 and _refused(node) is None
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and mb.loaded_version() == NEW


def test_an_archive_the_power_cut_spoiled_is_not_loaded(node, job):
    node.cut_at("mb_artist")
    spoiled = node.data / f"mbdump-{NEW}.tar.bz2"
    spoiled.write_bytes(spoiled.read_bytes()[:-20])
    job.finish_cut()
    assert _ended(job) and "checksum mismatch" in job.state["error"]
    assert not spoiled.exists() and mb.stats()["cut"] and _refused(node) is None
    job.finish_cut()
    assert not job.state["running"]                            # Update fetches it, no start


def test_a_first_load_that_was_cut_is_finished_too(node, job):
    node.cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")
    node.cur.execute("TRUNCATE mb_area, mb_artist, mb_tag")
    node.cut_at("mb_artist")
    assert not mb.stats()["loaded"]
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and mb.stats()["loaded"] and _frozen(node)


def test_a_table_emptied_for_its_load_is_asked_of_the_peers_again(node, monkeypatch):
    """A first load on a node of peers' slices, cut, and cut again in a table it had emptied: the ledger went on
    saying that the peers had answered for rows that were gone."""
    node.cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")
    node.cur.execute("TRUNCATE mb_area, mb_artist, mb_tag, mb_slice_fetches")
    node.cur.execute("INSERT INTO mb_artist (id, name) VALUES (7, 'A peer told of them')")
    node.cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES ('a peer told of them', 1)")

    def held():
        return node.one("SELECT count(*) FROM mb_artist") > 0, node.one("SELECT count(*) FROM mb_slice_fetches")
    node.cut_at("mb_artist", built=0)
    assert held() == (True, 1)                                  # the first empties nothing

    def copy(cur, statement, *a, real=mb.copy_rows):
        if "mb_artist_loading" in statement:
            raise Cut()
        real(cur, statement, *a)
    monkeypatch.setattr(mb, "copy_rows", copy)
    with pytest.raises(Cut):
        mb.download_and_load()
    assert held() == (False, 0)
    mb.mend()
    assert node.indexes() == node.whole                         # the module's database, as the next test takes it


@BY
def test_a_cut_load_of_before_the_record_is_told_by_its_lost_indexes(node, job, monkeypatch, by):
    """Mended, nothing of it would say that the catalogue holds two versions, and its marker says one: the start
    writes the record that release did not, of no version."""
    from desktop.p2p import mb_slice_queries
    monkeypatch.setattr(mb_slice_queries, "_WIRE_TABLES_POPULATED_SQL", "SELECT true")
    node.cut_at("mb_artist")
    node.cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.load_under_way'")
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and node.indexes() == node.whole
    assert mb.load_cut()["version"] is None and mb.cut_short() and mb.cut_on_disk() is None
    row = job.section()
    assert row["cut"] and row["loaded"] and mb.stats()["begun_bytes"] == mb.stats()["size_bytes"]
    assert mb_slice_queries.local_dump_available(node.conn) is None
    assert mb_slice_queries.dump_held(node.conn) == OLD
    job.finish_cut()
    assert not job.state["running"]
    _mirror(monkeypatch, OLD, node.publish(OLD))                # the version its marker names
    assert _asked(job, by) and mb.load_cut() is None and not job.section()["cut"]
    assert mb_slice_queries.local_dump_available(node.conn) == OLD


def test_the_definitions_are_kept_whole_or_not_at_all(node, tmp_path):
    """A file a power cut left empty says nothing, and stops no load."""
    saved = Path(mb._saved_ddl_path("mbdump"))
    saved.write_text("")
    assert not mb.cut_short()
    ddl = dump_common.collect_index_ddl(node.conn, ["mb_artist"], str(saved))
    assert json.loads(saved.read_text()) == ddl and len(ddl["mb_artist"]) == len(node.whole["mb_artist"])


def test_the_versions_file_is_kept_whole_or_not_at_all(node, job, monkeypatch):
    """The power went as it was written: an empty file beside a catalogue
    loaded whole had the next check fetch the 8 GB again."""
    from desktop import config_manager
    real = config_manager.sync_file

    def sync(fd):
        if ".VERSION." in os.readlink(f"/proc/self/fd/{fd}"):
            raise Cut()
        real(fd)
    with monkeypatch.context() as m:
        m.setattr(config_manager, "sync_file", sync)
        node.cut_at("nothing")
    assert mb.loaded_version() == OLD and [p.name for p in node.data.glob("*VERSION*")] == ["VERSION"]
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and mb.loaded_version() == NEW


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


def test_a_reader_from_before_the_load_sees_the_new_table_whole_or_none_of_it(node, scratch_dsn):
    """Its snapshot is older than the rows, which are frozen: it never saw
    the old table, and the new one's name is given only to all of it. Not
    frozen, they were none to it: an empty table. A pg_dump on that snapshot
    looks for the old table by its number and stops with an error, frozen or
    not; one that holds the tables already keeps the change of place waiting
    (test_backup_beside_a_load_db)."""
    import psycopg2
    reader = psycopg2.connect(scratch_dsn)
    reader.set_session(isolation_level="REPEATABLE READ")
    try:
        with reader.cursor() as cur:
            cur.execute("SELECT pg_export_snapshot()")
            snapshot = cur.fetchone()[0]
            node.publish(NEW)
            mb.stream_load("mbdump", NEW)
            cur.execute("SELECT name FROM mb_artist")
            assert sorted(name for name, in cur.fetchall()) == sorted(f"Artist {n} of {NEW}" for n in range(1, ROWS + 1))
            dump = subprocess.run(["pg_dump", "--data-only", "-t", "mb_artist", f"--snapshot={snapshot}", scratch_dsn],
                                  capture_output=True, text=True)
            assert dump.returncode != 0 and "Artist " not in dump.stdout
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
        mb.mend()
    else:
        node.publish(NEW)
        mb.stream_load("mbdump", NEW)
        assert node.one("SELECT count(*) FROM mb_artist WHERE name LIKE %s", f"%of {NEW}") == ROWS
    assert _keys(node) == keys and node.indexes() == node.whole


def test_deleting_a_half_loaded_catalogue_gives_its_tables_their_indexes_back(node, job):
    node.cut_at("mb_artist")
    spools = [node.data / name.replace("*", "l_artist_recording") for name in mb._spool_names()]
    for spool in spools:                                         # 1.3 GB of text, parked at the cut
        spool.write_text("1\t2\n")
    mb.delete_dump()
    assert not any(spool.exists() for spool in spools)
    assert node.indexes() == node.whole
    assert not mb.stats()["cut"] and not mb.stats()["loaded"] and not mb.cut_short()


def test_a_first_download_that_was_cut_is_said_and_deleted(node, job):
    """Gigabytes of an archive under a row that read "Not downloaded"."""
    mb.delete_dump()
    assert not job.section()["cut"]
    partial = node.data / f"mbdump-{NEW}.tar.bz2"
    partial.write_bytes(b"BZh9" * 100)
    row = job.section()
    assert row["cut"] and not row["loaded"] and row["cut_bytes"] == 400
    job.delete()
    assert not partial.exists() and not job.section()["cut"]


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
    (True, 26.0, 6.9), (True, 28.0, 6.9),
    (True, 23.5, 9.4),              # an older dump: what the new one is larger by, and the table twice
    # a first load, and one over a part of a catalogue that no record says is a cut load's
    (False, 0.0, 26.0), (False, 3.0, 23.0), (False, 16.0, 10.0), (False, 22.0, 6.9)])
def test_an_update_asks_for_the_room_its_largest_table_takes_twice(monkeypatch, tmp_path, whole, held,
                                                                   needs):
    """H6: TRUNCATE and COPY share a transaction, and PostgreSQL keeps the
    old rows until it commits; a disk with 11 GB free was let in. What a cut
    load asks: test_dump_cut_room_db."""
    monkeypatch.setattr(mb, "_DATA", str(tmp_path))
    monkeypatch.setattr(dump_common, "free_beside", lambda folder: 10 ** 11)
    monkeypatch.setattr(dump_common, "free_in_database", lambda: 10 ** 11)
    monkeypatch.setattr(mb, "stats", lambda: {"loaded": whole, "size_bytes": int(held * 1e9),
                                              "begun_bytes": int(held * 1e9)})
    monkeypatch.setattr(mb, "working_bytes", lambda: 0)
    monkeypatch.setattr(mb, "_spool_names", lambda: ())
    sizes = dump_sizes.MUSICBRAINZ
    grows, stays = (sizes.archive + needs) * dump_sizes.GROWTH, sizes.parked + sizes.working
    assert mb.disk_budget()["required_gb"] == math.ceil(round(grows + stays, 6))


def test_what_another_databases_load_parks_in_the_folder_is_not_touched(node, job, monkeypatch, scratch_dsn):
    """A launcher beside the Docker node of one checkout: the start of the one removed the text the other's load
    was to read, and that load failed. The launcher's role is no superuser."""
    import db_pool
    import psycopg2
    from psycopg2.extensions import make_dsn
    node.cur.execute("CREATE ROLE sautium_spool_probe LOGIN PASSWORD 'probe'")
    node.cur.execute("CREATE DATABASE sautium_test_a_second_node OWNER sautium_spool_probe")
    try:
        with monkeypatch.context() as other:
            other.setattr(db_pool, "_pool", db_pool.WaitedPool(1, 2, dsn=make_dsn(
                scratch_dsn, dbname="sautium_test_a_second_node", user="sautium_spool_probe", password="probe")))
            theirs = node.data / mb._spool_names()[0].replace("*", "mb_url")
            db_pool._pool.closeall()
        theirs.write_text("1\t2\n")
        assert not mb.cut_short() and not mb.stats()["cut"]
        ours = node.data / mb._spool_names()[0].replace("*", "mb_url")
        ours.write_text("1\t2\n")
        assert mb.cut_short()
        mb.mend()
        assert theirs.exists() and not ours.exists()
    finally:
        node.cur.execute("DROP DATABASE sautium_test_a_second_node")
        node.cur.execute("DROP ROLE sautium_spool_probe")
