"""An offline database's load asks for its room where its bytes go: the
archive's on the disk of its folder, whoever makes that folder, the tables'
where PostgreSQL keeps them. An installed launcher has no data folder, so from
0.3.0 to 0.3.21 it read "0.0 GB free" and could load neither database."""

import json
import os
import shutil
import subprocess
import sys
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
NOTHING = {"loaded": False, "size_bytes": 0, "begun_bytes": 0, "working_bytes": 0}
FAMILIES = pytest.mark.parametrize("loader,family", [(mb, "musicbrainz"), (lb, "listenbrainz")],
                                   ids=["musicbrainz", "listenbrainz"])


def _job(monkeypatch, loader, family):
    """The family's job on a node that holds nothing of it, and what it queued."""
    monkeypatch.setattr(loader, "stats", lambda: NOTHING)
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
        assert str(refused.value) == (f"insufficient disk: needs ~{budget['required_gb']} GB {said}, "
                                      f"{budget['free_gb']} GB free")
        assert budget["where"] == disk and needs <= budget["required_gb"] < needs + 1
        disks[disk] = budget["required_gb"] * GB
        job.start()                                 # less than the sum of the two
    assert len(queued) == 2


def test_one_disk_is_asked_for_both(monkeypatch, disks):
    """Read one after the other, a few MB written meanwhile."""
    job, queued = _job(monkeypatch, mb, "musicbrainz")
    disks.update(archive=41 * GB, database=41 * GB - 5_000_000)
    with pytest.raises(dump_job.InsufficientDisk, match=r"needs ~42 GB, \d"):
        job.start()
    assert mb.disk_budget()["where"] is None
    disks.update(archive=43 * GB, database=43 * GB - 5_000_000)
    job.start()
    assert queued


def test_the_models_still_to_come_are_kept_from_their_own_disk(monkeypatch, disks, tmp_path):
    """A launcher's model stack is written beside the application, as the
    archives are; a database on another disk loses nothing to it."""
    monkeypatch.setattr(mb, "stats", lambda: NOTHING)
    monkeypatch.setattr("ml_stack.to_write", lambda: 13 * GB)
    disks.update(archive=20 * GB, database=35 * GB)
    budget = mb.disk_budget()
    assert (budget["where"], budget["free_gb"], budget["kept_gb"], budget["can_fit"]) == ("archive", 7.0, 13.0, False)
    disks.update(archive=60 * GB)
    budget = mb.disk_budget()
    assert (budget["where"], budget["free_gb"], budget["kept_gb"], budget["can_fit"]) == ("database", 35.0, 0.0, True)


def test_a_refusal_never_names_as_free_what_it_asks_for(monkeypatch, disks):
    """"needs ~42 GB, 42.0 GB free": there were 41.96."""
    job, queued = _job(monkeypatch, mb, "musicbrainz")
    for free in (41_960_000_000, 41_999_999_999):
        disks.update(archive=free, database=free)
        with pytest.raises(dump_job.InsufficientDisk) as refused:
            job.start()
        assert str(refused.value) == "insufficient disk: needs ~42 GB, 41.9 GB free"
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
    with pytest.raises(dump_job.InsufficientDisk, match="where it is downloaded, 5.0 GB free"):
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
            raise psycopg2.OperationalError("no such role")
    monkeypatch.setattr("backup.pg_target", Server)
    assert dump_common.free_in_database() is None and "no such role" in caplog.text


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
