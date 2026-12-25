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
from tests.test_mb_cut_load_db import ByHand, Cut, _ended, _refused  # noqa: E402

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
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and job.state["finishes_cut"]
    row = job.section()
    assert row["loaded"] and not row["cut"] and row["version"] == NEW and _nothing_left(statistics)
    assert statistics.one("SELECT count(*) FROM lb_recording") == EACH
    job.finish_cut()                                        # and the next start finds nothing to do
    assert not job.state["running"]


def test_a_cut_update_leaves_the_older_version_whole(statistics, job):
    """The page's words for a cut update are of a catalogue of two versions:
    these tables change place both at once, so the row says nothing of it."""
    statistics.publish(OLD)
    lb.download_and_load()
    statistics.cut_at("change_place")
    row = job.section()
    assert row["loaded"] and row["version"] == OLD and not row["cut"]
    assert statistics.one("SELECT array_agg(DISTINCT dump_version) FROM lb_recording") == [OLD]
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and lb.loaded_version() == NEW and _nothing_left(statistics)


def test_a_cut_load_of_before_the_record_is_told_by_its_working_tables(statistics, job):
    statistics.cut_at("_aggregate")
    statistics.cur.execute("DELETE FROM user_settings WHERE key = 'listenbrainz.load_under_way'")
    assert job.section()["cut"]
    statistics.publish(NEW)                                 # it asks for the newest version
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and lb.loaded_version() == NEW and _nothing_left(statistics)


def test_a_cut_load_whose_archive_is_gone_or_spoiled_takes_the_newest_version(statistics, job):
    statistics.cut_at("_aggregate")
    archive = Path(lb._archive_path(NEW))
    archive.write_bytes(archive.read_bytes()[:-20])
    job.finish_cut()
    assert _ended(job) and "checksum mismatch" in job.state["error"]
    assert not archive.exists() and job.section()["cut"]    # the next one fetches it
    statistics.publish(NEWER)
    job.finish_cut()
    assert _ended(job) and job.state["error"] is None and lb.loaded_version() == NEWER and _nothing_left(statistics)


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
    assert _ended(job) and job.state["error"] and not path.exists() and _refused(statistics) == NEW
    assert lb.loaded_version() == OLD and lb.load_cut() is None and lb.stats()["loaded"]
    statistics.publish(NEWER)
    job.start()
    assert _ended(job) and job.state["error"] is None and lb.loaded_version() == NEWER
    assert _nothing_left(statistics) and _refused(statistics) is None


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
