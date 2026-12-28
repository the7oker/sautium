"""An offline database's load asks for its room where its bytes go: the
archive's on the disk of its folder, whoever makes that folder, the tables'
where PostgreSQL keeps them. An installed launcher has no data folder, so from
0.3.0 to 0.3.21 it read "0.0 GB free" and could load neither database."""

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

mb = pytest.importorskip("mb_dump_load")
lb = pytest.importorskip("lb_dump_load")
import dump_common  # noqa: E402
import dump_job  # noqa: E402

GB = 10 ** 9
NOTHING = {"loaded": False, "size_bytes": 0, "begun_bytes": 0}
FAMILIES = pytest.mark.parametrize("loader,family", [(mb, "musicbrainz"), (lb, "listenbrainz")],
                                   ids=["musicbrainz", "listenbrainz"])


def _holds_nothing(monkeypatch, loader):
    monkeypatch.setattr(loader, "stats", lambda: NOTHING)
    monkeypatch.setattr(loader, "working_bytes", lambda: 0)
    if loader is mb:
        monkeypatch.setattr(mb, "_spool_names", lambda: ("spool_*.tsv",))


def _job(monkeypatch, loader, family):
    """The family's job on a node that holds nothing of it, and what it queued."""
    _holds_nothing(monkeypatch, loader)
    monkeypatch.setattr(loader, "to_mend", lambda: False)
    monkeypatch.setattr("ml_stack.to_write", lambda: 0)
    job = dump_job.DumpJob(family, loader.__name__, family, read=lambda k: None, write=lambda k, v: None,
                           notify=lambda: None)
    queued = []
    monkeypatch.setattr(job, "_enqueue", lambda *a, **k: queued.append(a))
    return job, queued


@pytest.fixture
def disks(monkeypatch, tmp_path):
    """The archives' disk and the database's, in bytes free."""
    free = {"archive": 500 * GB, "database": 900 * GB}
    monkeypatch.setattr(dump_common, "free_beside", lambda folder: free["archive"])
    monkeypatch.setattr(dump_common, "free_in_database", lambda: free["database"])
    for loader in (mb, lb):
        monkeypatch.setattr(loader, "_DATA", str(tmp_path / loader.__name__))
    return free


# ── the folder nobody made ───────────────────────────────────────────────────

@pytest.mark.parametrize("made", [False, True], ids=["as installed", "the folder there"])
@FAMILIES
def test_a_first_download_starts_where_nothing_made_the_data_folder(tmp_path, monkeypatch, loader, family, made):
    """The launcher's tree as its installer lays it: <app>/backend, no <app>/data."""
    app = tmp_path / "app"
    (app / "backend").mkdir(parents=True)
    if made:
        (app / "data").mkdir()
    monkeypatch.setattr(loader, "_DATA", str(app / "data" / Path(loader._DATA).name))
    real = shutil.disk_usage
    monkeypatch.setattr(shutil, "disk_usage",
                        lambda p: real(p)._replace(free=500 * GB))      # the system's own error where p is not there
    monkeypatch.setattr(dump_common, "free_in_database", lambda: 500 * GB)
    job, queued = _job(monkeypatch, loader, family)
    job.start()
    assert queued


def test_the_loaders_own_folder_on_the_shipped_tree(tmp_path):
    """No stand-in: the payload's files in a new folder, the loader's own
    path, the real disk."""
    app = tmp_path / "app"
    for part in ("backend", "desktop"):
        shutil.copytree(REPO / part, app / part,
                        ignore=shutil.ignore_patterns("__pycache__", "data", "static", "python312", "ml"))
    env = {k: v for k, v in os.environ.items() if k not in ("MB_DUMP_DIR", "LB_DUMP_DIR", "PYTHONPATH")}
    out = subprocess.run([sys.executable, "-c",
                          "import sys, json; sys.path[:0] = [sys.argv[1] + '/backend', sys.argv[1]]\n"
                          "import mb_dump_load as mb, lb_dump_load as lb, dump_common\n"
                          "print(json.dumps([[m._DATA, dump_common.free_beside(m._DATA)] for m in (mb, lb)]))",
                          str(app)], cwd=str(app / "backend"), env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr[-2000:]
    (mb_folder, mb_free), (lb_folder, lb_free) = json.loads(out.stdout.splitlines()[-1])
    assert (mb_folder, lb_folder) == (str(app / "data" / "mbdump"), str(app / "data" / "lbdump"))
    assert mb_free > 0 and lb_free > 0 and not (app / "data").exists()


def test_the_nearest_folder_there_is_answers_for_one_to_come(tmp_path):
    here = shutil.disk_usage(tmp_path).free
    asked = dump_common.free_beside(str(tmp_path / "data" / "mbdump"))
    assert abs(asked - here) < GB


# ── one disk or two ──────────────────────────────────────────────────────────

@FAMILIES
def test_each_of_two_disks_is_asked_its_own_part(monkeypatch, disks, loader, family):
    """Every compose file: the archive in the checkout, the database in a
    volume. 26 GB of tables were let onto a volume with 12 free."""
    job, queued = _job(monkeypatch, loader, family)
    beside, within = loader.SIZES.asks(loader.SIZES.tables)
    for disk, needs, said in (("archive", beside, "where it is downloaded"),
                              ("database", within, "where the database is kept")):
        disks.update(archive=500 * GB, database=900 * GB)
        disks[disk] = int((needs - 1) * GB)
        with pytest.raises(dump_job.InsufficientDisk) as refused:
            job.start()
        budget = loader.disk_budget()
        assert str(refused.value) == (f"Not enough room {said}: this needs about {budget['required_gb']} GB, "
                                      f"and {budget['free_gb']} GB are free.")
        assert budget["where"] == disk and needs <= budget["required_gb"] < needs + 1
        disks[disk] = budget["required_gb"] * GB
        job.start()                                 # less than the sum of the two
    assert len(queued) == 2


def test_one_disk_is_asked_for_both(monkeypatch, disks):
    """Read one after the other, a few MB written meanwhile."""
    job, queued = _job(monkeypatch, mb, "musicbrainz")
    disks.update(archive=41 * GB, database=41 * GB - 5_000_000)
    with pytest.raises(dump_job.InsufficientDisk, match=r"^Not enough room on the disk: this needs about 42 GB, and \d"):
        job.start()
    assert mb.disk_budget()["where"] is None
    disks.update(archive=43 * GB, database=43 * GB - 5_000_000)
    job.start()
    assert queued


def test_the_models_still_to_come_are_kept_from_their_own_disk(monkeypatch, disks, tmp_path):
    """A launcher's model stack is written beside the application, as the
    archives are; a database on another disk loses nothing to it."""
    _holds_nothing(monkeypatch, mb)
    monkeypatch.setattr("ml_stack.to_write", lambda: 13 * GB)
    disks.update(archive=20 * GB, database=35 * GB)
    budget = mb.disk_budget()
    assert (budget["where"], budget["free_gb"], budget["kept_gb"], budget["can_fit"]) == ("archive", 7.0, 13.0, False)
    disks.update(archive=60 * GB)
    budget = mb.disk_budget()
    assert (budget["where"], budget["free_gb"], budget["kept_gb"], budget["can_fit"]) == ("database", 35.0, 0.0, True)


@pytest.fixture
def line(monkeypatch):
    """The two jobs on a node that holds neither database, asked for and never begun."""
    monkeypatch.setattr(dump_job, "_line", [])
    monkeypatch.setattr(dump_job, "_queue", queue.Queue())
    monkeypatch.setattr(dump_job, "_ensure_worker", lambda: None)
    monkeypatch.setattr("ml_stack.to_write", lambda: 0)
    jobs = []
    for loader, family in ((mb, "musicbrainz"), (lb, "listenbrainz")):
        _holds_nothing(monkeypatch, loader)
        monkeypatch.setattr(loader, "to_mend", lambda: False)
        jobs.append(dump_job.DumpJob(family, loader.__name__, family, read=lambda k: None, write=lambda k, v: None,
                                     notify=lambda: None))
    return jobs


def test_the_second_of_two_leaves_the_first_its_room(monkeypatch, disks, line, tmp_path):
    """Both asked for on a disk that takes either: the second was let in, and
    met it full hours later, with the first's tables in."""
    catalogue, statistics = line
    disks.update(archive=int(42.5 * GB), database=int(42.5 * GB))
    assert catalogue.disk_budget()["can_fit"]               # alone
    statistics.start()
    with pytest.raises(dump_job.InsufficientDisk) as refused:
        catalogue.start()
    assert str(refused.value) == ("Not enough room on the disk: this needs about 42 GB, and 41.4 GB are free "
                                  "once the listening statistics have their room.")
    assert statistics.disk_budget()["kept_for"] == []       # which counts nobody behind it
    # Its package goes as it ends, and what is in of its tables is in
    folder = Path(lb._DATA)
    folder.mkdir()
    with open(lb._package_path("20261215-000000"), "wb") as package:
        package.truncate(GB // 10)
    monkeypatch.setattr(lb, "stats", lambda: {**NOTHING, "size_bytes": GB * 9 // 10})
    assert catalogue.disk_budget()["kept_gb"] == 0
    catalogue.start()
    assert dump_job._line == [statistics, catalogue]


@pytest.mark.parametrize("on_disk", [False, True])
def test_a_starts_job_that_only_mends_keeps_no_room_from_the_other(monkeypatch, disks, line, on_disk):
    """It writes nothing: room was kept from the one for tables of the other that nobody was loading."""
    catalogue, statistics = line
    disks.update(archive=int(42.5 * GB), database=int(42.5 * GB))
    for name in ("cut_short", "to_mend"):
        monkeypatch.setattr(lb, name, lambda: True)
    monkeypatch.setattr(lb, "cut_on_disk", lambda: {"version": "20261215-000000"} if on_disk else None)
    statistics.finish_cut()
    assert statistics.state["running"] and catalogue.disk_budget()["can_fit"] is not on_disk
    statistics.start()                                      # asked for: it is to download, and takes its room
    assert not catalogue.disk_budget()["can_fit"]


def test_the_archive_that_goes_before_the_second_begins_is_its_room(monkeypatch, disks, line):
    """60 GB were free: 24.9 are the statistics' archive of a Sautium of before, which goes as their load begins.
    The catalogue was refused for its 42."""
    catalogue, statistics = line
    disks.update(archive=60 * GB, database=60 * GB)
    statistics.start()
    archive = Path(lb._DATA) / "listenbrainz-statistics-dump-20261215-000000.tar.zst"
    archive.parent.mkdir()
    with open(archive, "wb") as f:
        f.truncate(int(24.9 * GB))
    disks.update(archive=int(35.1 * GB), database=int(35.1 * GB))
    budget = catalogue.disk_budget()
    assert (budget["free_gb"], budget["kept_gb"], budget["kept_for"]) == (58.9, 0, [])
    catalogue.start()
    monkeypatch.setattr("ml_stack.to_write", lambda: 20 * GB)
    assert catalogue.disk_budget()["kept_for"] == ["models"] and catalogue.disk_budget()["free_gb"] == 38.9


def test_the_firsts_tables_are_kept_on_the_disk_they_go_to(monkeypatch, disks, line):
    catalogue, statistics = line
    disks.update(archive=40 * GB, database=30 * GB)
    catalogue.start()
    budget = statistics.disk_budget()
    assert (budget["where"], budget["free_gb"], budget["kept_for"], budget["can_fit"]) == (
        "database", 2.1, ["musicbrainz"], False)
    monkeypatch.setattr("ml_stack.to_write", lambda: 1 * GB)
    disks.update(archive=32 * GB, database=32 * GB)
    with pytest.raises(dump_job.InsufficientDisk, match="GB are free once the AI models and the music catalogue "
                                                        "have their room\\.$"):
        statistics.start()


def test_two_asked_for_at_the_same_moment_are_one_after_the_other(monkeypatch, line):
    catalogue, statistics = line
    asking, answer, ahead = threading.Event(), threading.Event(), []

    def first(*_):
        asking.set()
        answer.wait(10)
        return {"can_fit": True}
    monkeypatch.setattr(mb, "disk_budget", first)
    monkeypatch.setattr(lb, "disk_budget", lambda *before: ahead.extend(before) or {"can_fit": True})
    threads = [threading.Thread(target=job.start, daemon=True) for job in line]
    threads[0].start()
    assert asking.wait(10)
    threads[1].start()
    threads[1].join(0.3)
    answer.set()
    for thread in threads:
        thread.join(10)
    assert [family for family, _ in ahead] == ["musicbrainz"] and dump_job._line == [catalogue, statistics]


def test_a_job_leaves_the_line_with_its_end(monkeypatch, line):
    catalogue, _ = line
    monkeypatch.setattr(mb, "disk_budget", lambda *_: {"can_fit": True})
    monkeypatch.setattr(mb, "cut_short", lambda: False)
    monkeypatch.setattr(mb, "download_and_load", lambda *a, **k: 1 / 0)
    catalogue.start()
    threading.Thread(target=dump_job._drain, daemon=True).start()
    dump_job._queue.join()
    assert dump_job._line == [] and "division" in catalogue.state["error"]


def test_a_refusal_never_names_as_free_what_it_asks_for(monkeypatch, disks):
    """It read "needs ~42 GB, 42.0 GB free": there were 41.96."""
    job, queued = _job(monkeypatch, mb, "musicbrainz")
    for free in (41_960_000_000, 41_999_999_999):
        disks.update(archive=free, database=free)
        with pytest.raises(dump_job.InsufficientDisk) as refused:
            job.start()
        assert str(refused.value) == ("Not enough room on the disk: this needs about 42 GB, and 41.9 GB "
                                      "are free.")
    disks.update(archive=42 * GB, database=42 * GB)
    job.start()
    assert queued


# ── a disk that does not say ─────────────────────────────────────────────────

def test_a_disk_that_does_not_say_is_not_a_full_one(monkeypatch, disks):
    job, queued = _job(monkeypatch, mb, "musicbrainz")
    disks["database"] = None
    budget = mb.disk_budget()
    assert budget["can_fit"] and budget["unknown"] == ["database"] and budget["where"] == "archive"
    disks["archive"] = 5 * GB                       # the other is asked its part all the same
    with pytest.raises(dump_job.InsufficientDisk, match="where it is downloaded: .* and 5.0 GB are free"):
        job.start()
    disks["archive"] = None
    budget = mb.disk_budget()
    assert budget["can_fit"] and budget["free_gb"] is None and budget["unknown"] == ["archive", "database"]
    job.start()
    assert queued


def test_a_measurement_that_fails_is_unknown_and_said(monkeypatch, tmp_path, caplog):
    def fails(place):
        raise OSError("the device is not ready")
    monkeypatch.setattr(shutil, "disk_usage", fails)
    assert dump_common.free_beside(str(tmp_path)) is None and "the device is not ready" in caplog.text

    import psycopg2

    class Server:
        maintenance_db = "postgres"

        def connect(self, dbname, admin):
            raise psycopg2.OperationalError("sorry, too many clients already")
    monkeypatch.setattr("backup.pg_target", Server)
    with pytest.raises(dump_common.NoDatabase, match="^Sautium could not reach its own database"):
        dump_common.free_in_database()
    assert "sorry, too many clients" in caplog.text         # the driver's words are the log's


def test_a_server_that_gives_no_connection_lets_no_load_onto_a_full_disk(monkeypatch, disks):
    """Read as a disk that does not say, it left one with 15 GB free to a load of 42: the archive's part alone
    was asked, as where the database is on another."""
    from fastapi import HTTPException
    from routers import settings
    job, queued = _job(monkeypatch, mb, "musicbrainz")
    disks["archive"] = 15 * GB

    def none():
        raise dump_common.NoDatabase("Sautium could not reach its own database. Try again in a minute.")
    monkeypatch.setattr(dump_common, "free_in_database", none)
    for asked in (lambda: settings._dump_update(job, False), lambda: settings._dump_status(job)):
        with pytest.raises(HTTPException) as said:
            asked()
        assert said.value.status_code == 503 and "could not reach its own database" in said.value.detail
    assert not queued and job.state["error"] == (
        "Sautium could not reach its own database. Try again in a minute.")


def test_the_database_says_what_is_free_where_it_keeps_its_data(scratch_dsn, monkeypatch):
    """Asked by the role that may: SHOW data_directory is a superuser's."""
    import psycopg2
    from psycopg2.extensions import parse_dsn
    from desktop.node_backup import PgTarget
    at = parse_dsn(scratch_dsn)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DROP ROLE IF EXISTS sautium_room_probe")
        cur.execute("CREATE ROLE sautium_room_probe LOGIN PASSWORD 'probe'")
    try:
        def target(admin):
            return PgTarget(host=at["host"], port=int(at["port"]), dbname=at["dbname"], user="sautium_room_probe",
                            password="probe", admin_user=at["user"] if admin else None,
                            admin_password=at.get("password") if admin else None, maintenance_db=at["dbname"])
        monkeypatch.setattr("backup.pg_target", lambda: target(admin=True))
        assert dump_common.free_in_database() > 0
        monkeypatch.setattr("backup.pg_target", lambda: target(admin=False))
        assert dump_common.free_in_database() is None
    finally:
        with conn.cursor() as cur:
            cur.execute("DROP ROLE sautium_room_probe")
        conn.close()
