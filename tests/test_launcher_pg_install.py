"""The launcher's PostgreSQL: its binaries and its data folder
(desktop/db_init.ensure_postgres, initialize_cluster; MAC-PG-1, B-513).

The binaries follow the release's pin on both platforms: pgsql/ARTIFACT says
what the tree was made from, and a tree made from anything else — another
minor, a tree from before the record, none at all on a Mac that ran
Homebrew's PostgreSQL — is fetched, unpacked beside it and swapped in whole,
the server on the data folder stopped first. The data folder is the node:
never deleted. One of another major is refused with its reason and left as
it is; one no PostgreSQL opens (no PG_VERSION) is moved aside and said.

The archives here are made in the test and served as file:// artifacts; the
pg_ctl and initdb runs are stand-ins that record what they were asked."""

import hashlib
import io
import lzma
import tarfile
import types
import zipfile
from pathlib import Path

import pytest

from desktop import db_init, downloads, utils
from desktop.downloads import Artifact


def tar_xz(path: Path, files: dict) -> Path:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            tf.addfile(info, io.BytesIO(data))
    path.write_bytes(lzma.compress(raw.getvalue()))
    return path


def pinned(monkeypatch, name: str, archive: Path) -> Artifact:
    artifact = Artifact(archive.as_uri(), hashlib.sha256(archive.read_bytes()).hexdigest())
    monkeypatch.setitem(downloads.ARTIFACTS, name, artifact)
    return artifact


class PgCtl:
    """pg_ctl as the steps run it: `status` says running while `running`,
    `stop` stops it unless told to fail. Each call records the pg_ctl it ran
    and what the tree at pgsql/ was at that moment."""

    def __init__(self, root: Path, running=False, stop_fails=False):
        self.root, self.running, self.stop_fails = root, running, stop_fails
        self.calls = []

    def __call__(self, cmd, env=None, timeout=60):
        marker = self.root / "pgsql" / "which"
        self.calls.append((Path(cmd[0]).relative_to(self.root).as_posix(), cmd[1],
                           marker.read_text() if marker.exists() else None))
        if cmd[1] == "status":
            return types.SimpleNamespace(returncode=0 if self.running else 3, stdout="", stderr="")
        if self.stop_fails:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="pg_ctl: server does not shut down")
        self.running = False
        return types.SimpleNamespace(returncode=0, stdout="server stopped", stderr="")


@pytest.fixture
def node(tmp_path, monkeypatch):
    """A launcher root with the macOS asset of this machine's architecture
    pinned (pg_artifact), its data folder beside it."""
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(utils, "get_project_root", lambda: root)
    monkeypatch.setattr(db_init, "get_pg_data_dir", lambda: tmp_path / "pgdata")
    monkeypatch.setattr(db_init, "IS_WINDOWS", False)
    archive = tar_xz(tmp_path / "asset.tar.xz", {
        "pgsql/bin/postgres": b"18.7", "pgsql/bin/pg_ctl": b"new pg_ctl", "pgsql/which": b"new",
        "pgsql/share/postgresql/extension/vector.control": b"default_version = '1.0.0'\n",
        "README": b"outside the tree: not unpacked"})
    artifact = pinned(monkeypatch, db_init.pg_artifact(), archive)
    pg_ctl = PgCtl(root)
    monkeypatch.setattr(db_init, "_run_pg_cmd", pg_ctl)
    return types.SimpleNamespace(root=root, data=tmp_path / "pgdata", artifact=artifact, pg_ctl=pg_ctl,
                                 name=db_init.pg_artifact())


def old_tree(root: Path, record: str = None) -> None:
    (root / "pgsql" / "bin").mkdir(parents=True)
    (root / "pgsql" / "bin" / "pg_ctl").write_bytes(b"old pg_ctl")
    (root / "pgsql" / "which").write_text("old")
    (root / "pgsql" / "only-in-the-old-tree").write_text("x")
    if record is not None:
        (root / "pgsql" / "ARTIFACT").write_text(record)


def test_a_missing_tree_is_fetched_from_the_pin_and_a_tree_of_the_pin_is_kept(node, monkeypatch):
    said = []
    assert db_init.ensure_postgres(said.append) is None
    pgsql = node.root / "pgsql"
    assert (pgsql / "bin" / "postgres").read_bytes() == b"18.7"
    assert (pgsql / "ARTIFACT").read_text() == f"{node.name} {node.artifact.sha256}\n"
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql"]       # no archive, no staging
    assert said[0].startswith("Downloading PostgreSQL — 0") and said[-1] == "Unpacking PostgreSQL…"
    # Nothing ran on the data folder, so nothing was stopped
    assert [c[1] for c in node.pg_ctl.calls] == ["status"]

    monkeypatch.setattr(db_init, "fetch", lambda *a, **k: pytest.fail("a tree of the pin fetched again"))
    assert db_init.ensure_postgres(said.append) is None


@pytest.mark.parametrize("record", [None, "postgresql-macos-arm64 " + "0" * 64 + "\n"])
def test_a_tree_of_another_pin_is_replaced_whole_after_its_server_stops(node, record):
    """A tree from before the record, or of another release's pin: the
    server still on the data folder is stopped by the old tree's pg_ctl
    while that tree is still in place, then the new tree takes its place."""
    old_tree(node.root, record and record.replace("postgresql-macos-arm64", node.name))
    node.pg_ctl.running = True
    assert db_init.ensure_postgres() is None
    assert node.pg_ctl.calls == [("pgsql/bin/pg_ctl", "status", "old"), ("pgsql/bin/pg_ctl", "stop", "old")]
    pgsql = node.root / "pgsql"
    assert (pgsql / "which").read_text() == "new" and not (pgsql / "only-in-the-old-tree").exists()
    assert (pgsql / "ARTIFACT").read_text() == f"{node.name} {node.artifact.sha256}\n"
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql"]


def test_a_server_that_does_not_stop_keeps_the_old_tree_and_the_next_start_begins_clean(node):
    old_tree(node.root)
    node.pg_ctl.running, node.pg_ctl.stop_fails = True, True
    said = db_init.ensure_postgres()
    assert said == ("PostgreSQL could not be updated: the database's server did not stop "
                    "(pg_ctl: server does not shut down)")
    assert (node.root / "pgsql" / "which").read_text() == "old"
    assert (node.root / "pgsql.new").exists()            # the next start removes it

    node.pg_ctl.stop_fails = False
    assert db_init.ensure_postgres() is None
    assert (node.root / "pgsql" / "which").read_text() == "new"
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql"]


def test_a_download_that_fails_says_so_and_leaves_the_tree(node, monkeypatch):
    old_tree(node.root)
    monkeypatch.setitem(downloads.ARTIFACTS, node.name, Artifact(node.artifact.url, "0" * 64))
    said = db_init.ensure_postgres()
    assert said.startswith("PostgreSQL, the database, did not download (")
    assert "is not the file this release pins" in said
    assert said.endswith("check the internet connection, then start Sautium again.")
    assert (node.root / "pgsql" / "which").read_text() == "old"
    assert not list(node.root.glob("_postgresql_download*"))
    assert node.pg_ctl.calls == []


def test_a_mac_that_ran_homebrews_postgresql_moves_once_and_is_said(node, monkeypatch):
    """No tree of the launcher's own and a data folder: the database moves to
    the release's PostgreSQL. Homebrew's server, if one still runs on the
    folder, is stopped by the new pg_ctl (any build of the major stops it);
    Homebrew's packages are not touched."""
    monkeypatch.setattr(db_init, "IS_MACOS", True)
    node.data.mkdir()
    (node.data / "PG_VERSION").write_text("18\n")
    node.pg_ctl.running = True
    assert db_init.moving_from_homebrew()
    said = []
    assert db_init.ensure_postgres(said.append) is None
    assert said[0].startswith("Moving the database to Sautium's own PostgreSQL 18.7 (once) — 0")
    assert node.pg_ctl.calls == [("pgsql.new/pgsql/bin/pg_ctl", "status", None),
                                 ("pgsql.new/pgsql/bin/pg_ctl", "stop", None)]
    assert (node.root / "pgsql" / "which").read_text() == "new"
    assert not db_init.moving_from_homebrew()
    assert (node.data / "PG_VERSION").read_text() == "18\n"


def test_windows_takes_its_zip_by_its_parts_and_pgvector_again_into_the_new_tree(node, tmp_path, monkeypatch):
    """Windows' tree is EDB's zip but pgAdmin and the rest; pgvector is not in
    it, so a new tree has its pgvector installed again (ensure_pgvector_windows
    keyed by the same record)."""
    monkeypatch.setattr(db_init, "IS_WINDOWS", True)
    assert db_init.pg_artifact() == "postgresql"
    edb = tmp_path / "edb.zip"
    with zipfile.ZipFile(edb, "w") as zf:
        zf.writestr("pgsql/bin/pg_ctl.exe", b"MZ")
        zf.writestr("pgsql/which", b"new")
        zf.writestr("pgsql/lib/libpq.dll", b"MZ")
        zf.writestr("pgsql/share/extension/plpgsql.control", b"")
        zf.writestr("pgsql/pgAdmin 4/bin/pgAdmin4.exe", b"MZ")
    edb_pin = pinned(monkeypatch, "postgresql", edb)
    vector = tmp_path / "pgvector.zip"
    with zipfile.ZipFile(vector, "w") as zf:
        zf.writestr("pgvector/lib/vector.dll", b"MZ")
        zf.writestr("pgvector/share/extension/vector.control", b"default_version = '0.8.1'")
    vector_pin = pinned(monkeypatch, "pgvector", vector)
    # The tree an earlier release made: 18.4's, pgvector in it, no record
    old_tree(node.root)
    (node.root / "pgsql" / "lib").mkdir()
    (node.root / "pgsql" / "lib" / "vector.dll").write_bytes(b"MZ")

    assert db_init.ensure_postgres() is None
    pgsql = node.root / "pgsql"
    assert sorted(p.relative_to(pgsql).as_posix() for p in pgsql.rglob("*") if p.is_file()) == [
        "ARTIFACT", "bin/pg_ctl.exe", "lib/libpq.dll", "share/extension/plpgsql.control"]
    assert db_init.ensure_pgvector_windows() is None
    assert (pgsql / "lib" / "vector.dll").exists() and (pgsql / "share" / "extension" / "vector.control").exists()
    assert (pgsql / "ARTIFACT").read_text() == (f"pgvector {vector_pin.sha256}\n"
                                                f"postgresql {edb_pin.sha256}\n")
    monkeypatch.setattr(db_init, "fetch", lambda *a, **k: pytest.fail("fetched again"))
    assert db_init.ensure_postgres() is None and db_init.ensure_pgvector_windows() is None


def test_the_pins_are_this_releases_major():
    """Both platforms' archives are of EXPECTED_PG_MAJOR: initialize_cluster
    refuses a data folder of another, so a pin of another major would refuse
    every node's."""
    major = str(db_init.EXPECTED_PG_MAJOR)
    assert downloads.MACOS_PG["postgresql"].split(".")[0] == major
    assert f"/postgresql-{major}." in downloads.ARTIFACTS["postgresql"].url
    for arch in ("arm64", "x86_64"):
        artifact = downloads.ARTIFACTS[f"postgresql-macos-{arch}"]
        assert artifact == Artifact(downloads.MACOS_PG["assets"][arch]["url"],
                                    downloads.MACOS_PG["assets"][arch]["sha256"])
        assert artifact.url.endswith(f"/macos-pg-{downloads.MACOS_PG['release']}/pg-macos-{arch}.tar.xz")


# -- the data folder (B-513) --------------------------------------------------------------

class InitDb:
    def __init__(self, fails=False):
        self.fails, self.ran = fails, []

    def __call__(self, cmd, env=None, timeout=60):
        self.ran.append(cmd)
        if self.fails:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="initdb: error: invalid locale settings")
        data = Path(cmd[cmd.index("-D") + 1])
        (data / "PG_VERSION").write_text("18\n")
        (data / "postgresql.conf").write_text("# initdb's\n")
        (data / "pg_hba.conf").write_text("# initdb's\n")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    data = tmp_path / "Sautium" / "pgdata"
    monkeypatch.setattr(db_init, "get_pg_data_dir", lambda: data)
    monkeypatch.setattr(db_init, "get_pg_bin_dir", lambda: tmp_path / "bin")
    monkeypatch.setattr(db_init, "_pg_memory_tier", lambda: "")
    initdb = InitDb()
    monkeypatch.setattr(db_init, "_run_pg_cmd", initdb)
    return types.SimpleNamespace(data=data, initdb=initdb)


def test_a_cluster_of_the_major_is_kept_and_a_new_one_made_where_there_is_none(cluster):
    assert db_init.initialize_cluster("pw") is None
    assert len(cluster.initdb.ran) == 1
    conf = (cluster.data / "postgresql.conf").read_text()
    assert "\nhnsw.iterative_scan = off\n" in conf
    assert not (cluster.data.parent / ".pwfile").exists()

    assert db_init.initialize_cluster("pw") is None
    assert len(cluster.initdb.ran) == 1


def test_a_folder_of_another_major_is_refused_and_left_as_it_is(cluster):
    cluster.data.mkdir(parents=True)
    (cluster.data / "PG_VERSION").write_text("17\n")
    (cluster.data / "base").mkdir()
    (cluster.data / "base" / "1").write_text("the node's rows")
    said = db_init.initialize_cluster("pw")
    assert said == ("The database didn't start: its folder is from PostgreSQL 17, and this Sautium runs "
                    f"PostgreSQL 18. Nothing was changed: the folder ({cluster.data}) is kept as it is.")
    assert cluster.initdb.ran == []
    assert (cluster.data / "base" / "1").read_text() == "the node's rows"
    assert sorted(p.name for p in cluster.data.parent.iterdir()) == ["pgdata"]


def test_a_folder_no_postgresql_opens_is_moved_aside_and_said(cluster):
    cluster.data.mkdir(parents=True)
    (cluster.data / "global").mkdir()
    (cluster.data / "global" / "pg_control").write_text("half an initdb")
    notes, said = [], []
    assert db_init.initialize_cluster("pw", progress_cb=said.append, notes=notes) is None
    [aside] = [p for p in cluster.data.parent.iterdir() if p.name != "pgdata"]
    assert aside.name.startswith("pgdata.incomplete-")
    assert (aside / "global" / "pg_control").read_text() == "half an initdb"
    line = (f"The database folder could not be opened (it has no PG_VERSION): it was moved aside to "
            f"{aside}, and a new database was made.")
    assert notes == [line] and said[0] == line
    assert (cluster.data / "PG_VERSION").exists() and len(cluster.initdb.ran) == 1


def test_an_empty_folder_is_used_and_an_initdb_that_fails_says_why(cluster, monkeypatch):
    cluster.data.mkdir(parents=True)
    monkeypatch.setattr(db_init, "_run_pg_cmd", InitDb(fails=True))
    said = db_init.initialize_cluster("pw")
    assert said == "The database could not be created (initdb): initdb: error: invalid locale settings"
    assert sorted(p.name for p in cluster.data.parent.iterdir()) == ["pgdata"]
    assert not (cluster.data.parent / ".pwfile").exists()


def test_an_existing_cluster_gets_pgvectors_settings_once(tmp_path, monkeypatch):
    monkeypatch.setattr(db_init, "_pg_memory_tier", lambda: "")
    (tmp_path / "postgresql.conf").write_text("# a cluster made before the setting\njit = off\n")
    db_init._ensure_conf_settings(tmp_path)
    conf = (tmp_path / "postgresql.conf").read_text()
    assert conf.count("hnsw.iterative_scan = off\n") == 1
    db_init._ensure_conf_settings(tmp_path)
    assert (tmp_path / "postgresql.conf").read_text() == conf


def test_the_launcher_and_the_docker_node_state_pgvectors_settings_alike():
    yaml = pytest.importorskip("yaml")
    repo = Path(__file__).resolve().parent.parent
    launcher = {line.replace(" ", "") for line in db_init._PGVECTOR_SETTINGS.splitlines()
                if line and not line.startswith("#")}
    for name in ("docker-compose.yml", "docker-compose.wsl.yml", "docker-compose.mac.yml",
                 "docker-compose.pi.yml"):
        flags = yaml.safe_load((repo / name).read_text(encoding="utf-8"))["services"]["postgres"]["command"]
        assert {f for f in flags.split() if f.startswith(("hnsw.", "ivfflat."))} == launcher, name
