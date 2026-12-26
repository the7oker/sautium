"""A load of the listening statistics cut in the middle is finished at the next
start, as the MusicBrainz one is: nothing said it had been cut, the page read
"Not downloaded" with 31 GB of it on the disk, and Delete was not offered.

The real loader over a database of the test's own and an archive of a few
hundred rows; no mirror is asked: what asks one fails the test."""

import hashlib
import io
import json
import sys
import tarfile
import types
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import dump_job  # noqa: E402
from tests.test_mb_cut_load_db import BY, ByHand, Cut, _asked, _ended, _failed, _night, _refused  # noqa: E402

lb = pytest.importorskip("lb_dump_load")
zstandard = pytest.importorskip("zstandard")

OLD, NEW, NEWER = "20261201-000002", "20261215-000002", "20261222-000002"
USERS, EACH = 6, 60                                         # who listened, and to how many recordings each


def _archive(folder, version, each=EACH):
    """The dump tool's two members read here, of a listener a line."""
    def member(kind):
        return b"".join(json.dumps({"user_id": user, "data": [
            {f"{kind}_mbid": str(uuid.uuid5(uuid.NAMESPACE_OID, f"{kind} {n}")), "listen_count": user + n + 1,
             "artist_mbids": [str(uuid.uuid5(uuid.NAMESPACE_OID, f"artist {n}"))]}
            for n in range(each)]}).encode() + b"\n" for user in range(USERS))
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, text in (("artists_all_time", member("artist")), ("recordings_all_time", member("recording"))):
            info = tarfile.TarInfo(f"listenbrainz-statistics-dump-x/lbdump/statistics/{name}.jsonl")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))
    path = Path(lb._archive_path(version))
    path.write_bytes(zstandard.ZstdCompressor().compress(raw.getvalue()))
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def statistics(scratch_dsn, tmp_path, monkeypatch):
    """A node with no statistics, and what the mirror gives once `publish`ed:
    a version whose archive is on the disk already."""
    import db_pool
    import psycopg2
    pool = db_pool.WaitedPool(1, 6, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(lb, "_DATA", str(tmp_path))
    monkeypatch.setattr(lb, "STAGE_BATCH_DOCS", 2)

    def asked(*a, **k):
        raise AssertionError("the mirror was asked")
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
        digest = _archive(tmp_path, version, each)
        monkeypatch.setattr(lb, "latest_version", lambda: (version, "http://mirror/" + version))
        monkeypatch.setattr(lb, "expected_sha256", lambda url: digest)
        monkeypatch.setattr(lb, "download_resumable", lambda *a, **k: None)
    n.publish = publish

    def cut_at(place, version=NEW):
        """The machine goes off as `place`, a function of the loader's, is come to."""
        publish(version)

        def cut(*a, **k):
            raise Cut()
        with monkeypatch.context() as m:
            m.setattr(lb, place, cut)
            with pytest.raises(Cut):
                lb.download_and_load()
        for name in ("latest_version", "expected_sha256", "download_resumable"):
            monkeypatch.setattr(lb, name, asked)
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


@pytest.mark.parametrize("place", ["_stage", "_aggregate", "rebuild_indexes", "change_place", "_mark_loaded"])
def test_a_cut_first_load_is_said_and_finished_at_the_next_start_with_no_network(statistics, job, place):
    statistics.cut_at(place)
    row = job.section()
    assert row["cut"] and not row["loaded"]
    archive = Path(lb._archive_path(NEW)).stat().st_size
    assert row["cut_bytes"] >= archive + lb.working_bytes() > 0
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
    statistics.cut_at("_aggregate")
    statistics.cur.execute("DELETE FROM user_settings WHERE key = 'listenbrainz.load_under_way'")
    assert job.section()["cut"]
    job.finish_cut()                                        # puts right what it left, and asks no mirror
    assert _ended(job) and job.state["error"] is None and not lb.cut_short()
    assert job.section()["cut"]                             # its archive, for Download or Delete
    statistics.publish(NEW)
    assert _asked(job, "Update") and lb.loaded_version() == NEW and _nothing_left(statistics)


def test_a_start_downloads_nothing_for_a_table_an_older_load_left(statistics, job, monkeypatch):
    """0.3.21's update that failed for the disk, the automatic update off: the first start of the next release
    fetched 25 GB."""
    statistics.publish(OLD)
    lb.download_and_load()
    monkeypatch.setattr(lb, "latest_version", lambda: 1 / 0)
    statistics.cur.execute("CREATE TABLE lb_stage_recording (n int)")
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and _nothing_left(statistics) and lb.loaded_version() == OLD


@BY
@pytest.mark.parametrize("newest", [NEWER, OLD], ids=["a newer one", "the one held"])
def test_a_cut_update_whose_archive_is_gone_is_finished_when_asked_for(statistics, job, by, newest):
    statistics.publish(OLD)
    lb.download_and_load()
    statistics.cut_at("change_place")
    Path(lb._archive_path(NEW)).unlink()
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and lb.load_cut() and not lb.to_mend()
    job.finish_cut()
    assert not job.state["running"]
    statistics.publish(newest)
    assert _asked(job, by) and lb.loaded_version() == newest and lb.stats()["loaded"]
    # The older one held is the mirror's newest: these tables were never touched, and nothing is left to finish
    assert lb.load_cut() is None and not job.section()["cut"]


def test_a_cut_load_whose_archive_is_spoiled_takes_the_newest_version_when_asked(statistics, job):
    statistics.cut_at("_aggregate")
    archive = Path(lb._archive_path(NEW))
    archive.write_bytes(archive.read_bytes()[:-20])
    job.finish_cut()
    assert _ended(job) and "checksum mismatch" in job.state["error"]
    assert not archive.exists() and job.section()["cut"]
    job.finish_cut()
    assert _ended(job) and job.section()["cut"]             # no start fetches it
    statistics.publish(NEWER)
    assert _asked(job, "Update") and lb.loaded_version() == NEWER and _nothing_left(statistics)


@pytest.mark.parametrize("bad", ["a member missing", "a listener short", "a broken stream", "no archive"])
def test_a_bad_archive_is_removed_and_the_next_update_takes_the_newest(statistics, job, monkeypatch, bad):
    """Its checksum is the mirror's. The older statistics are whole, so nothing is left to finish."""
    statistics.publish(OLD)
    lb.download_and_load()
    statistics.publish(NEW)
    path = Path(lb._archive_path(NEW))
    text = zstandard.ZstdDecompressor().decompress(path.read_bytes())
    path.write_bytes({"a member missing": lambda: zstandard.compress(text.replace(b"recordings_all", b"recordings_not")),
                      "a listener short": lambda: zstandard.compress(text.replace(b'{"user_id": 3', b'{"user_id" 33')),
                      "a broken stream": lambda: path.read_bytes()[:200] + bytes(200),
                      "no archive": lambda: b"<html>Not found</html>"}[bad]())
    monkeypatch.setattr(lb, "expected_sha256", lambda url, digest=hashlib.sha256(path.read_bytes()).hexdigest(): digest)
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


def test_a_machine_short_of_memory_costs_no_download(statistics, job, monkeypatch):
    """What zstd says of memory it was not given is an error of the archive's kind: 25 GB went for it, and their
    version was refused."""
    def broken(*a, **k):
        raise zstandard.ZstdError("zstd decompress error: Allocation error : not enough memory")
    statistics.publish(NEW)
    with monkeypatch.context() as m:
        m.setattr(zstandard, "ZstdDecompressor", lambda: types.SimpleNamespace(stream_reader=broken))
        job.start()
        assert _ended(job) and "not enough memory" in job.state["error"]
    assert Path(lb._archive_path(NEW)).exists() and job.section()["cut"]
    job.finish_cut()                                        # the next start: with no network, and it has the memory
    assert _ended(job) and job.state["error"] is None and lb.loaded_version() == NEW and _nothing_left(statistics)
    assert statistics.one("SELECT count(*) FROM user_settings WHERE key = 'listenbrainz.dump_refused'") == 0


def test_a_bad_archive_says_nothing_of_the_persons_account(statistics, job, monkeypatch):
    """One key held both until 2026-12-26: a bad archive read as the account's token refused, and no listen was
    kept for it any more; a good load took a true refusal away."""
    import listenbrainz_auth
    listenbrainz_auth.connect("a-token", "listener", True)
    statistics.publish(NEW)
    path = Path(lb._archive_path(NEW))
    path.write_bytes(b"<html>Not found</html>")
    monkeypatch.setattr(lb, "expected_sha256", lambda url, digest=hashlib.sha256(path.read_bytes()).hexdigest(): digest)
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


def test_an_archive_another_load_took_leaves_no_record(statistics, job, monkeypatch):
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
        Path(lb._archive_path(NEW)).write_bytes(b"x" * 1000)
    assert job.section()["cut"]                             # so the page offers it
    job.delete()
    assert _nothing_left(statistics) and not job.section()["cut"] and not job.section()["loaded"]


def test_the_start_finishes_a_cut_load_of_either_database():
    """In the lifespan itself, off the event loop, before the night's check."""
    source = (BACKEND / "main.py").read_text()
    start = source.index("for job in (mb_job, lb_job):")
    assert "job.finish_cut" in source[start:start + 100] and source.index("nightly.start()") > start
