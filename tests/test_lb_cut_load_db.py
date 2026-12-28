"""A load of the listening statistics cut in the middle is finished at the next
start, as the MusicBrainz one is: nothing said it had been cut, the page read
"Not downloaded" with 31 GB of it on the disk, and Delete was not offered.

The real loader over a database of the test's own and a package of a hundred
rows; nobody is asked for anything: what fetches fails the test."""

import functools
import hashlib
import io
import json
import sys
import tarfile
import time
import types
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import dump_common  # noqa: E402
import dump_job  # noqa: E402
from tests.test_mb_cut_load_db import BY, ByHand, Cut, _asked, _ended, _failed, _night, _refused  # noqa: E402

lb = pytest.importorskip("lb_dump_load")
zstandard = pytest.importorskip("zstandard")

OLD, NEW, NEWER = "20261201-000002", "20261215-000002", "20261222-000002"
EACH = 60                                                   # recordings, and as many artists


def _ids(kind, n):
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"{kind} {n}"))


def _package(version, texts=None, each=EACH):
    """What scripts/lb-tables.py makes, on the disk; its bytes' own words of themselves (desktop/lb_tables.json)."""
    texts = texts or {
        "NOTICE": b"whose they are",
        "artists.tsv.zst": zstandard.compress(b"".join(
            f"{_ids('artist', n)}\t{10 * n + 1}\t{n + 1}\n".encode() for n in range(each))),
        "recordings.tsv.zst": zstandard.compress(b"".join(
            f"{_ids('recording', n)}\t{10 * n + 1}\t{n + 1}\t{{{_ids('artist', n)}}}\n".encode() for n in range(each)))}
    path = Path(lb._package_path(version))
    with tarfile.open(path, "w") as tar:
        for name, text in texts.items():
            info = tarfile.TarInfo(name)
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))
    return _pin(version, path)


def _pin(version, path):
    return {"version": version, "url": "http://releases/" + path.name, "size": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


@pytest.fixture
def statistics(scratch_dsn, tmp_path, tmp_path_factory, monkeypatch):
    """A node with no statistics, and what its Sautium names once `publish`ed:
    a version whose package is on the disk already."""
    import db_pool
    import psycopg2
    pool = db_pool.WaitedPool(1, 6, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(lb, "_DATA", str(tmp_path))
    monkeypatch.setattr(lb.published, "LB_PACKAGE", tmp_path_factory.mktemp("tree") / "lb_tables.json")

    def asked(*a, **k):
        raise AssertionError("the package was fetched")
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    n = types.SimpleNamespace(cur=conn.cursor(), conn=conn, data=tmp_path)
    n.cur.execute("DELETE FROM user_settings WHERE key LIKE 'listenbrainz.%'")
    n.cur.execute("TRUNCATE lb_recording, lb_artist")

    def one(sql, *params):
        n.cur.execute(sql, params)
        return n.cur.fetchone()[0]
    n.one = one

    def publish(version, each=EACH):
        lb.published.LB_PACKAGE.write_text(json.dumps(_package(version, each=each)))
        monkeypatch.setattr(lb, "download_resumable", lambda *a, **k: None)
    n.publish = publish

    def spoil(version, change):
        """`change` of the package's bytes, and the tree names it so all the same."""
        path = Path(lb._package_path(version))
        path.write_bytes(change(path.read_bytes()))
        lb.published.LB_PACKAGE.write_text(json.dumps(_pin(version, path)))
        return path
    n.spoil = spoil

    def cut_at(place, version=NEW):
        """The machine goes off as `place`, a function of the loader's, is come to."""
        publish(version)

        def cut(*a, **k):
            raise Cut()
        with monkeypatch.context() as m:
            m.setattr(lb, place, cut)
            with pytest.raises(Cut):
                lb.download_and_load()
        monkeypatch.setattr(lb, "download_resumable", asked)
    n.cut_at = cut_at
    try:
        yield n
    finally:
        conn.close()
        pool.closeall()


@pytest.fixture
def job(statistics, monkeypatch):
    monkeypatch.setattr("ml_stack.to_write", lambda: 0)
    monkeypatch.setattr(lb, "disk_budget", lambda: {"can_fit": True, "required_gb": 1, "free_gb": 10})
    store = {}
    return dump_job.DumpJob("listenbrainz", "lb_dump_load", "listenbrainz", read=store.get,
                            write=store.__setitem__, notify=lambda: None)


def _nothing_left(node) -> bool:
    return (not list(node.data.iterdir()) and not lb.working_bytes() and lb.load_cut() is None
            and not lb.cut_short())


@pytest.mark.parametrize("place", ["_fill", "_put_in_use", "rebuild_indexes", "change_place", "_mark_loaded"])
def test_a_cut_first_load_is_said_and_finished_at_the_next_start_with_no_network(statistics, job, place):
    statistics.cut_at(place)
    row = job.section()
    assert row["cut"] and not row["loaded"]
    package = Path(lb._package_path(NEW)).stat().st_size
    assert row["cut_bytes"] >= package + lb.working_bytes() > 0
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and job.state["finishes_cut"]
    row = job.section()
    assert row["loaded"] and not row["cut"] and row["version"] == NEW and _nothing_left(statistics)
    assert statistics.one("SELECT count(*) FROM lb_recording") == EACH
    job.finish_cut()                                        # and the next start finds nothing to do
    assert not job.state["running"]


def test_a_cut_update_leaves_the_older_version_whole(statistics, job):
    """These tables change place both at once: the row says that the older
    ones are still in use."""
    statistics.publish(OLD)
    lb.download_and_load()
    statistics.cut_at("change_place")
    row = job.section()
    assert row["loaded"] and row["version"] == OLD and row["cut"] and row["cut_bytes"] is None
    assert statistics.one("SELECT array_agg(DISTINCT dump_version) FROM lb_recording") == [OLD]
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and lb.loaded_version() == NEW and _nothing_left(statistics)


def test_a_cut_load_of_before_the_record_is_told_by_its_working_tables(statistics, job):
    statistics.cut_at("_put_in_use")
    statistics.cur.execute("DELETE FROM user_settings WHERE key = 'listenbrainz.load_under_way'")
    assert job.section()["cut"]
    job.finish_cut()                                        # puts right what it left, and fetches nothing
    assert _ended(job) and job.state["error"] is None and not lb.cut_short()
    assert job.section()["cut"]                             # its package, for Download or Delete
    statistics.publish(NEW)
    assert _asked(job, "Update") and lb.loaded_version() == NEW and _nothing_left(statistics)


def test_a_start_downloads_nothing_for_a_table_an_older_load_left(statistics, job, monkeypatch):
    """0.3.21's update that failed for the disk, the automatic update off: the first start of the next release
    fetched 25 GB."""
    statistics.publish(OLD)
    lb.download_and_load()
    monkeypatch.setattr(lb, "download", lambda *a, **k: 1 / 0)
    statistics.cur.execute("CREATE TABLE lb_stage_recording (n int)")
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and _nothing_left(statistics) and lb.loaded_version() == OLD


def _of_before(node, version):
    """A load of the 25 GB archive itself, cut in its staging: all that a Sautium of before 2026-12-27 left of it."""
    node.cur.execute("CREATE UNLOGGED TABLE lb_stage_recording (n int); INSERT INTO lb_stage_recording VALUES (1)")
    dump_common.record_load("listenbrainz.load_under_way", version, "0" * 64, lb.stats()["begun_bytes"], [])
    archive = node.data / f"listenbrainz-statistics-dump-{version}.tar.zst"
    archive.write_bytes(b"of the dump tool")
    return archive


@BY
@pytest.mark.parametrize("held", [None, OLD], ids=["a first load", "an update"])
@pytest.mark.parametrize("version", [OLD, NEW], ids=["of an older dump", "of the package's own dump"])
def test_a_cut_load_of_the_dump_itself_is_made_anew_from_the_package(statistics, job, by, held, version):
    """The start takes its staging tables, gigabytes, and nothing else by itself: the row says it was cut. A part of
    the package is no whole one for the dump's version."""
    if held:
        statistics.publish(held)
        lb.download_and_load()
    archive = _of_before(statistics, version)
    statistics.publish(NEW)
    part = Path(lb._package_path(NEW))
    part.write_bytes(part.read_bytes()[:-200])
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and not lb.working_bytes() and archive.exists()
    assert job.section()["cut"] and lb.loaded_version() == held
    statistics.publish(NEW)
    assert _asked(job, by) and job.state["error"] is None and lb.loaded_version() == NEW and _nothing_left(statistics)


@BY
def test_a_newer_dump_a_node_made_its_own_tables_of_is_kept(statistics, job, by):
    """Until 2026-12-27 a node took MetaBrainz's newest by itself: an update to a Sautium that names an older one
    changes nothing, and takes what is on the disk of an archive."""
    statistics.publish(NEWER)
    lb.download_and_load()
    archive = _of_before(statistics, "20261229-000002")
    statistics.publish(NEW)
    assert _asked(job, by) and job.state["error"] is None
    assert lb.loaded_version() == NEWER and lb.stats()["loaded"] and not archive.exists() and lb.load_cut() is None


@BY
@pytest.mark.parametrize("newest", [NEWER, OLD], ids=["a newer one", "the one held"])
def test_a_cut_update_whose_package_is_gone_is_finished_when_asked_for(statistics, job, by, newest):
    statistics.publish(OLD)
    lb.download_and_load()
    statistics.cut_at("change_place")
    Path(lb._package_path(NEW)).unlink()
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and lb.load_cut() and not lb.to_mend()
    job.finish_cut()
    assert not job.state["running"]
    statistics.publish(newest)
    assert _asked(job, by) and lb.loaded_version() == newest and lb.stats()["loaded"]
    # The Sautium of before is put back, and names the one held: these tables were never touched, and nothing is
    # left to finish
    assert lb.load_cut() is None and not job.section()["cut"]


def test_a_cut_load_whose_package_is_spoiled_takes_the_newest_version_when_asked(statistics, job):
    statistics.cut_at("_put_in_use")
    package = Path(lb._package_path(NEW))
    package.write_bytes(package.read_bytes()[:-20])
    job.finish_cut()
    assert _ended(job) and "checksum mismatch" in job.state["error"]
    assert not package.exists() and job.section()["cut"]
    job.finish_cut()
    assert _ended(job) and job.section()["cut"]             # no start fetches it
    statistics.publish(NEWER)
    assert _asked(job, "Update") and lb.loaded_version() == NEWER and _nothing_left(statistics)


@pytest.mark.parametrize("bad", ["a text missing", "a row short", "a broken stream", "no archive"])
def test_a_bad_package_is_removed_and_the_next_update_takes_the_newest(statistics, job, bad):
    """Its checksum is the tree's. The older statistics are whole, so nothing is left to finish."""
    statistics.publish(OLD)
    lb.download_and_load()
    statistics.publish(NEW)
    path = Path(lb._package_path(NEW))
    with tarfile.open(path) as tar:
        texts = {m.name: tar.extractfile(m).read() for m in tar}
    recordings = texts.pop("recordings.tsv.zst")
    if bad == "a text missing":
        lb.published.LB_PACKAGE.write_text(json.dumps(_package(NEW, texts)))
    elif bad == "a row short":
        lb.published.LB_PACKAGE.write_text(json.dumps(_package(NEW, {
            **texts, "recordings.tsv.zst": zstandard.compress(zstandard.decompress(recordings).replace(b"\t11\t", b"\t"))})))
    else:
        statistics.spoil(NEW, {"a broken stream": lambda b: b.replace(recordings, recordings[:200] + bytes(len(recordings) - 200)),
                               "no archive": lambda b: b"<html>Not found</html>"}[bad])
    job.start()
    assert _ended(job) and job.state["error"] and path.exists() and _failed(statistics, kept=True) == NEW
    assert _night(statistics, job, "listenbrainz", after=4) == "refused" and not job.state["running"]
    assert _refused(statistics) is None and lb.loaded_version() == OLD and lb.stats()["loaded"]
    assert _night(statistics, job, "listenbrainz", after=24) is True
    assert _ended(job) and job.state["error"] and not path.exists() and _refused(statistics) == NEW
    assert lb.loaded_version() == OLD and lb.load_cut() is None and lb.stats()["loaded"]
    assert _night(statistics, job, "listenbrainz", after=48) == "refused" and not job.state["running"]
    statistics.publish(NEWER)
    job.start()
    assert _ended(job) and job.state["error"] is None and lb.loaded_version() == NEWER
    assert _nothing_left(statistics) and _refused(statistics) is None


@pytest.mark.parametrize("version", [NEW, NEWER], ids=["the same dump's, mended", "a later dump's"])
def test_the_next_sautiums_package_is_tried_by_the_night_where_the_last_was_refused(statistics, job, version):
    """What is refused is the package, by its sum, and not all there will be of its dump."""
    statistics.publish(NEW)
    path = statistics.spoil(NEW, lambda b: b"<html>Not found</html>")
    job.start()                                             # the first failure is forgiven
    assert _ended(job) and path.exists()
    job.start()
    assert _ended(job) and job.state["error"] and not path.exists() and _refused(statistics) == NEW
    assert _night(statistics, job, "listenbrainz", after=48) == "refused" and not job.state["running"]
    statistics.publish(version)
    assert _night(statistics, job, "listenbrainz", after=48) is True
    assert _ended(job) and job.state["error"] is None and lb.loaded_version() == version


def _served(statistics, monkeypatch, *answers):
    """The package of NEW is not on the disk; each download gives the next of `answers`, None the package itself."""
    statistics.publish(NEW)
    path = Path(lb._package_path(NEW))
    good, answers = path.read_bytes(), list(answers)
    path.unlink()

    def download(url, to, *a, **k):
        answer = answers.pop(0)
        Path(to).write_bytes(good if answer is None else answer)
    monkeypatch.setattr(lb, "download_resumable", download)
    return path


def test_bytes_that_are_not_the_packages_are_asked_for_again_another_night(statistics, job, monkeypatch):
    """One page of an error in place of the file, and no night asked again until the next release."""
    statistics.publish(OLD)
    lb.download_and_load()
    path = _served(statistics, monkeypatch, b"<html>Sorry</html>", None)
    assert job.nightly_check(time.time() + 24 * 3600) is True
    assert _ended(job) and "checksum mismatch" in job.state["error"] and not path.exists()
    assert lb.loaded_version() == OLD and lb.stats()["loaded"] and lb.load_cut() is None
    assert statistics.one("SELECT count(*) FROM user_settings WHERE key = 'listenbrainz.dump_refused'") == 0
    assert job.nightly_check(time.time() + 48 * 3600) is True
    assert _ended(job) and job.state["error"] is None and lb.loaded_version() == NEW and _nothing_left(statistics)


def test_two_downloads_of_one_package_do_not_write_into_one_file(statistics, monkeypatch):
    path, seconds = _served(statistics, monkeypatch, None, b"never written"), []

    def first(url, to, *a, download=lb.download_resumable, **k):
        with pytest.raises(RuntimeError, match="^a dump load is running$"):
            lb.download(lb.package())
        seconds.append(path.exists())
        download(url, to)
    monkeypatch.setattr(lb, "download_resumable", first)
    lb.download_and_load()
    assert seconds == [False] and lb.loaded_version() == NEW
    with lb.alone(lb.LB_FETCH_LOCK_KEY):
        assert statistics.one("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'") == 1
    assert statistics.one("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'") == 0


def test_new_rows_and_their_version_are_one_step(statistics, monkeypatch):
    """A node that went down between the two signed the new counts under the old version until its load was finished."""
    statistics.publish(OLD)
    lb.download_and_load()
    statistics.publish(NEW)
    seen = []

    def looks(*a, place, **k):
        seen.append((statistics.one("SELECT min(dump_version) FROM lb_recording"), lb.loaded_version()))
        return place(*a, **k)
    for name in ("change_place", "record_load"):
        monkeypatch.setattr(lb, name, functools.partial(looks, place=getattr(lb, name)))
    lb.download_and_load()
    assert seen == [(OLD, OLD)] * 2 and lb.loaded_version() == NEW
    assert statistics.one("SELECT (SELECT xmin::text FROM pg_class WHERE oid = 'lb_recording'::regclass) = "
                          "(SELECT xmin::text FROM user_settings WHERE key = 'listenbrainz.db_version')")
    # The planner knows them as they come into use
    assert statistics.one("SELECT count(DISTINCT tablename) FROM pg_stats "
                          "WHERE tablename IN ('lb_recording', 'lb_artist')") == 2


def test_a_record_with_no_sum_is_no_reason_to_fail(statistics, job):
    statistics.publish(NEW)
    statistics.cur.execute("INSERT INTO user_settings (key, value) VALUES ('listenbrainz.load_under_way', %s::jsonb)",
                           (json.dumps({"version": NEW}),))
    assert lb.cut_on_disk() is None
    lb.download_and_load()
    assert lb.loaded_version() == NEW and _nothing_left(statistics)


@pytest.mark.parametrize("speaks", ["nothing", "a refusal that keeps it", "a wish"])
def test_a_current_nights_check_takes_away_the_archives_nothing_speaks_of(statistics, job, speaks):
    """Up to 25 GB lay there for ever: the night said "current" and the row offered only to delete them."""
    statistics.publish(NEW)
    lb.download_and_load()
    left = [statistics.data / f"listenbrainz-statistics-dump-{OLD}.tar.zst", Path(lb._package_path(OLD))]
    for path in left:
        path.write_bytes(bytes(100))
    (statistics.data / "a person's.txt").write_text("not ours")
    if speaks == "a wish":
        job._write("listenbrainz.dump_wished", True)
    elif speaks != "nothing":
        job._write("listenbrainz.dump_refused", {"version": NEWER, "at": 0, "kept": True})
    assert job.nightly_check(time.time() + 3600) is False
    assert job._read("listenbrainz.last_check")["outcome"] == "current"
    assert [p.exists() for p in left] == [speaks != "nothing"] * 2 and (statistics.data / "a person's.txt").exists()


@pytest.mark.parametrize("dump", [NEW, NEWER], ids=["the package's own", "a later one"])
def test_an_archive_a_sautium_of_before_refused_says_nothing_of_the_package(statistics, job, dump):
    """The 25 GB of that dump were no good on this machine; the package is another file, never tried here. Its first
    failure is a first one too."""
    statistics.cur.execute("INSERT INTO user_settings (key, value) VALUES ('listenbrainz.dump_refused', %s::jsonb)",
                           (json.dumps({"version": dump, "at": 0, "kept": False, "newer_than": None, "sha256": None}),))
    statistics.publish(NEW)
    good = Path(lb._package_path(NEW)).read_bytes()
    path = statistics.spoil(NEW, lambda b: b"<html>Not found</html>")
    assert _night(statistics, job, "listenbrainz", after=48) is True
    assert _ended(job) and job.state["error"] and path.exists() and _failed(statistics, kept=True) == NEW
    path.write_bytes(good)
    lb.published.LB_PACKAGE.write_text(json.dumps(_pin(NEW, path)))
    assert _night(statistics, job, "listenbrainz", after=48) is True
    assert _ended(job) and lb.loaded_version() == NEW and _refused(statistics) is None


def test_a_machine_short_of_memory_costs_no_download(statistics, job, monkeypatch):
    """What zstd says of memory it was not given is an error of the archive's kind: 25 GB went for it in 0.3.21, and
    their version was refused."""
    def broken(*a, **k):
        raise zstandard.ZstdError("zstd decompress error: Allocation error : not enough memory")
    statistics.publish(NEW)
    with monkeypatch.context() as m:
        m.setattr(zstandard, "ZstdDecompressor", lambda: types.SimpleNamespace(stream_reader=broken))
        job.start()
        assert _ended(job) and "not enough memory" in job.state["error"]
    assert Path(lb._package_path(NEW)).exists() and job.section()["cut"]
    job.finish_cut()                                        # the next start: with no network, and it has the memory
    assert _ended(job) and job.state["error"] is None and lb.loaded_version() == NEW and _nothing_left(statistics)
    assert statistics.one("SELECT count(*) FROM user_settings WHERE key = 'listenbrainz.dump_refused'") == 0


def test_a_bad_package_says_nothing_of_the_persons_account(statistics, job):
    """One key held both until 2026-12-26: a bad archive read as the account's token refused, and no listen was
    kept for it any more; a good load took a true refusal away."""
    import listenbrainz_auth
    listenbrainz_auth.connect("a-token", "listener", True)
    statistics.publish(NEW)
    statistics.spoil(NEW, lambda b: b"<html>Not found</html>")
    for _ in range(2):                                      # refused at the second, where the first is forgiven
        job.start()
        assert _ended(job) and job.state["error"]
    assert listenbrainz_auth.submitting() and not listenbrainz_auth.refused() and _refused(statistics) == NEW

    listenbrainz_auth.token_refused(listenbrainz_auth.credentials()[1])
    statistics.publish(NEWER)
    job.start()
    assert _ended(job) and lb.loaded_version() == NEWER and _refused(statistics) is None
    assert listenbrainz_auth.refused()
    lb.delete_dump()
    assert listenbrainz_auth.refused() and not listenbrainz_auth.submitting()


@pytest.mark.parametrize("place", ["lb_dump_load.rebuild_indexes", "lb_dump_load._mark_loaded"],
                         ids=["at a table", "past the last"])
def test_what_a_load_by_hand_loaded_meanwhile_is_not_loaded_again(statistics, job, monkeypatch, place):
    statistics.publish(NEW)
    loads = []
    monkeypatch.setattr(lb, "stream_load", lambda *a, load=lb.stream_load, **k: (loads.append(a), load(*a, **k))[1])
    by_hand = ByHand(monkeypatch, lb, place)
    job.finish_cut()
    by_hand.ends_beside(job, statistics)
    assert job.state["error"] is None and len(loads) == 1
    assert lb.loaded_version() == NEW and _nothing_left(statistics)


def test_a_package_another_load_took_leaves_no_record(statistics, job, monkeypatch):
    """A load by hand of another version began meanwhile: it removes what is not its own."""
    statistics.publish(OLD)
    lb.download_and_load()
    statistics.publish(NEW)
    monkeypatch.setattr(lb, "verified", lambda path, *a: Path(path).unlink() or path)
    job.start()
    assert _ended(job) and "dump not found" in job.state["error"]
    assert lb.load_cut() is None and lb.loaded_version() == OLD


@pytest.mark.parametrize("cut", ["in the load", "in the download"])
def test_delete_takes_all_a_cut_load_left(statistics, job, cut):
    if cut == "in the load":
        statistics.cut_at("rebuild_indexes")
        assert lb.working_bytes()
    else:
        Path(lb._package_path(NEW)).write_bytes(b"x" * 1000)
    assert job.section()["cut"]                             # so the page offers it
    job.delete()
    assert _nothing_left(statistics) and not job.section()["cut"] and not job.section()["loaded"]


def test_the_start_finishes_a_cut_load_of_either_database():
    """In the lifespan itself, off the event loop, before the night's check."""
    source = (BACKEND / "main.py").read_text()
    start = source.index("for job in (mb_job, lb_job):")
    assert "job.finish_cut" in source[start:start + 100] and source.index("nightly.start()") > start
