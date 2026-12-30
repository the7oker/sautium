"""The launcher's PostgreSQL: its binaries and its data folder
(desktop/db_init.ensure_postgres, initialize_cluster; MAC-PG-1, B-513).

The binaries follow the release's pin on both platforms: pgsql/ARTIFACT says
what the tree was made from, and a tree made from anything else — another
minor, a tree from before the record, none at all on a Mac that ran
Homebrew's PostgreSQL — is fetched, unpacked beside it and swapped in whole,
the server on the data folder stopped first. A new tree that cannot be
made or swapped in leaves a node on the tree of the major it has; a start
cut short is finished by the next. The data folder is the node: never
deleted. A cluster of another major is refused before the binaries are
touched and left as it is; a folder that is no cluster (no
global/pg_control) is moved aside and said; initdb makes a cluster beside
it, renamed into place only once whole.

The archives here are made in the test and served as file:// artifacts; the
pg_ctl and initdb runs, and the server on the data folder, are stand-ins
that record what they were asked."""

import hashlib
import io
import lzma
import os
import shutil
import subprocess
import tarfile
import types
import zipfile
from pathlib import Path

import pytest

from desktop import db_init, downloads, utils, vc_runtime
from desktop.downloads import Artifact
from tests import vc_redist_fakes
from tests.power_cut import Disk, PowerCut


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
    """pg_ctl as the steps run it: `--version` says the version its file
    holds, `stop` stops the server unless told to fail. A stop records the
    pg_ctl it ran and what the tree at pgsql/ was at that moment.
    `postmaster` stands in for the server postmaster.pid names while
    `running` (db_init._running_postmaster)."""

    def __init__(self, root: Path, running=False, stop_fails=False):
        self.root, self.running, self.stop_fails = root, running, stop_fails
        self.calls = []

    def __call__(self, cmd, env=None, timeout=60):
        if cmd[1] == "--version":
            return types.SimpleNamespace(returncode=0, stdout=Path(cmd[0]).read_text(), stderr="")
        marker = self.root / "pgsql" / "which"
        self.calls.append((Path(cmd[0]).relative_to(self.root).as_posix(), cmd[1],
                           marker.read_text() if marker.exists() else None))
        if self.stop_fails:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="pg_ctl: server does not shut down")
        self.running = False
        return types.SimpleNamespace(returncode=0, stdout="server stopped", stderr="")

    def postmaster(self, data_dir):
        return types.SimpleNamespace(pid=4242, wait=lambda timeout: None) if self.running else None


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
        "pgsql/bin/postgres": b"18.7", "pgsql/bin/pg_ctl": b"pg_ctl (PostgreSQL) 18.7\n", "pgsql/which": b"new",
        "pgsql/share/postgresql/extension/vector.control": b"default_version = '1.0.0'\n",
        "README": b"outside the tree: not unpacked"})
    artifact = pinned(monkeypatch, db_init.pg_artifact(), archive)
    pg_ctl = PgCtl(root)
    monkeypatch.setattr(db_init, "_run_pg_cmd", pg_ctl)
    monkeypatch.setattr(db_init, "_running_postmaster", pg_ctl.postmaster)
    return types.SimpleNamespace(root=root, data=tmp_path / "pgdata", artifact=artifact, pg_ctl=pg_ctl,
                                 name=db_init.pg_artifact())


def old_tree(root: Path, record: str = None, major: int = 18, at: str = "pgsql") -> None:
    """A tree an earlier release made, `major`.4's, at root/`at`."""
    (root / at / "bin").mkdir(parents=True)
    (root / at / "bin" / "pg_ctl").write_text(f"pg_ctl (PostgreSQL) {major}.4\n")
    (root / at / "which").write_text("old")
    (root / at / "only-in-the-old-tree").write_text("x")
    if record is not None:
        (root / at / "ARTIFACT").write_text(record)


def test_a_missing_tree_is_fetched_from_the_pin_and_a_tree_of_the_pin_is_kept(node, monkeypatch):
    said = []
    assert db_init.ensure_postgres(said.append) is None
    pgsql = node.root / "pgsql"
    assert (pgsql / "bin" / "postgres").read_bytes() == b"18.7"
    assert (pgsql / "ARTIFACT").read_text() == f"{node.name} {node.artifact.sha256}\n"
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql"]       # no archive, no staging
    assert said[0].startswith("Downloading PostgreSQL — 0") and said[-1] == "Unpacking PostgreSQL…"
    # Nothing ran on the data folder, so nothing was stopped
    assert node.pg_ctl.calls == []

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
    assert node.pg_ctl.calls == [("pgsql/bin/pg_ctl", "stop", "old")]
    pgsql = node.root / "pgsql"
    assert (pgsql / "which").read_text() == "new" and not (pgsql / "only-in-the-old-tree").exists()
    assert (pgsql / "ARTIFACT").read_text() == f"{node.name} {node.artifact.sha256}\n"
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql"]


def test_a_server_that_does_not_stop_leaves_the_node_on_its_tree_and_the_next_start_takes_the_staged_one(
        node, monkeypatch):
    old_tree(node.root)
    node.pg_ctl.running, node.pg_ctl.stop_fails = True, True
    assert db_init.ensure_postgres() is None
    assert (node.root / "pgsql" / "which").read_text() == "old"
    staged = node.root / "pgsql.new" / "pgsql"
    assert (staged / "ARTIFACT").read_text() == f"{node.name} {node.artifact.sha256}\n"

    node.pg_ctl.stop_fails = False
    monkeypatch.setattr(db_init, "fetch", lambda *a, **k: pytest.fail("a staged tree fetched again"))
    assert db_init.ensure_postgres() is None
    assert (node.root / "pgsql" / "which").read_text() == "new"
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql"]


def test_a_download_that_fails_leaves_a_node_on_its_tree_and_stops_one_with_none(node, monkeypatch):
    monkeypatch.setitem(downloads.ARTIFACTS, node.name, Artifact(node.artifact.url, "0" * 64))
    old_tree(node.root)
    assert db_init.ensure_postgres() is None
    assert (node.root / "pgsql" / "which").read_text() == "old"
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql"]
    assert node.pg_ctl.calls == []

    shutil.rmtree(node.root / "pgsql")
    said = db_init.ensure_postgres()
    assert said.startswith("PostgreSQL, the database, did not download (")
    assert "is not the file this release pins" in said
    assert said.endswith("it was not used. Press Try Again; if this comes back, save a report for support.")
    assert list(node.root.iterdir()) == []


def test_a_tree_of_another_major_is_no_tree_to_run_on(node, monkeypatch):
    """A tree whose pg_ctl is of another major (a tree an older release
    pinned, never this one's data folder) is not run on while the new one
    cannot be had."""
    old_tree(node.root, major=17)
    monkeypatch.setitem(downloads.ARTIFACTS, node.name, Artifact(node.artifact.url, "0" * 64))
    assert db_init.ensure_postgres().startswith("PostgreSQL, the database, did not download (")


def test_a_cluster_of_another_major_is_refused_before_the_binaries_are_touched(node, monkeypatch):
    old_tree(node.root)
    (node.data / "global").mkdir(parents=True)
    (node.data / "global" / "pg_control").write_bytes(b"17's")
    (node.data / "PG_VERSION").write_text("17\n")
    monkeypatch.setattr(db_init, "fetch", lambda *a, **k: pytest.fail("fetched for a refused folder"))
    assert db_init.ensure_postgres() == (
        "The database didn't start: its folder is from PostgreSQL 17, and this Sautium runs PostgreSQL 18. "
        f"Nothing was changed: the folder ({node.data}) is kept as it is.")
    assert (node.root / "pgsql" / "which").read_text() == "old"
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql"]


def test_a_new_tree_that_cannot_take_the_place_puts_the_old_one_back(node, monkeypatch):
    """The second rename refused (a file of the new tree held, Windows): the
    old tree goes back, the new one stays staged for the next start."""
    old_tree(node.root)
    replace = os.replace

    def held(src, dst):
        if Path(src) == node.root / "pgsql.new" / "pgsql":
            raise PermissionError(13, "The process cannot access the file", str(src))
        replace(src, dst)

    monkeypatch.setattr(db_init.os, "replace", held)
    assert db_init.ensure_postgres() is None
    assert (node.root / "pgsql" / "which").read_text() == "old"
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql", "pgsql.new"]

    monkeypatch.setattr(db_init.os, "replace", replace)
    assert db_init.ensure_postgres() is None
    assert (node.root / "pgsql" / "which").read_text() == "new"


def test_a_start_cut_short_between_the_renames_is_finished_by_the_next(node, monkeypatch):
    """The old tree aside and the new one still staged: the old goes back,
    then the staged one takes its place, nothing fetched."""
    old_tree(node.root, at="pgsql.old")
    db_init._stage(node.name, node.artifact, node.root, node.root / "pgsql.new", None)
    monkeypatch.setattr(db_init, "fetch", lambda *a, **k: pytest.fail("a staged tree fetched again"))
    node.pg_ctl.running = True
    assert db_init.ensure_postgres() is None
    assert node.pg_ctl.calls == [("pgsql/bin/pg_ctl", "stop", "old")]
    assert (node.root / "pgsql" / "which").read_text() == "new"
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql"]


def test_a_tree_of_the_pin_with_the_old_one_still_aside_drops_the_old(node, monkeypatch):
    """The new tree in place, the old one aside, and a crash before the old
    one went: nothing to fetch, the leftover goes."""
    old_tree(node.root, f"{node.name} {node.artifact.sha256}\n")
    old_tree(node.root, at="pgsql.old")
    monkeypatch.setattr(db_init, "fetch", lambda *a, **k: pytest.fail("fetched"))
    assert db_init.ensure_postgres() is None
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql"]


def test_a_tree_of_the_pin_found_aside_alone_is_put_back(node, monkeypatch):
    old_tree(node.root, f"{node.name} {node.artifact.sha256}\n", at="pgsql.old")
    monkeypatch.setattr(db_init, "fetch", lambda *a, **k: pytest.fail("fetched"))
    assert db_init.ensure_postgres() is None
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql"]
    assert (node.root / "pgsql" / "which").read_text() == "old"


def test_an_old_tree_held_open_keeps_the_node_on_it(node, monkeypatch):
    """The first rename refused (a file of the running tree held, Windows):
    the node starts on its tree, the new one staged for the next start."""
    old_tree(node.root)
    replace = os.replace

    def held(src, dst):
        if Path(src) == node.root / "pgsql":
            raise PermissionError(13, "The process cannot access the file", str(src))
        replace(src, dst)

    monkeypatch.setattr(db_init.os, "replace", held)
    assert db_init.ensure_postgres() is None
    assert (node.root / "pgsql" / "which").read_text() == "old"
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql", "pgsql.new"]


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
    assert node.pg_ctl.calls == [("pgsql.new/pgsql/bin/pg_ctl", "stop", None)]
    assert (node.root / "pgsql" / "which").read_text() == "new"
    assert not db_init.moving_from_homebrew()
    assert (node.data / "PG_VERSION").read_text() == "18\n"


def test_a_homebrew_server_that_does_not_stop_stops_the_move_and_says_why(node, monkeypatch):
    monkeypatch.setattr(db_init, "IS_MACOS", True)
    node.data.mkdir()
    (node.data / "PG_VERSION").write_text("18\n")
    node.pg_ctl.running, node.pg_ctl.stop_fails = True, True
    assert db_init.ensure_postgres() == ("PostgreSQL could not be updated: the database's server did not stop "
                                         "(pg_ctl: server does not shut down)")
    assert not (node.root / "pgsql").exists() and db_init.moving_from_homebrew()


def test_the_server_is_the_process_postmaster_pid_names_and_dates(tmp_path):
    """postmaster.pid names the server by its number and its start: a number
    gone, or another process's now (started at another time), names no
    server, and nothing is signalled."""
    psutil = pytest.importorskip("psutil")
    assert db_init._running_postmaster(tmp_path) is None
    server = subprocess.Popen(["sleep", "60"])
    try:
        started = int(psutil.Process(server.pid).create_time())
        (tmp_path / "postmaster.pid").write_text(f"{server.pid}\n{tmp_path}\n{started}\n5432\n")
        assert db_init._running_postmaster(tmp_path).pid == server.pid
        (tmp_path / "postmaster.pid").write_text(f"{server.pid}\n{tmp_path}\n{started - 86400}\n5432\n")
        assert db_init._running_postmaster(tmp_path) is None
    finally:
        server.kill()
        server.wait()
    (tmp_path / "postmaster.pid").write_text(f"{2 ** 22 + 1}\n{tmp_path}\n{started}\n")
    assert db_init._running_postmaster(tmp_path) is None
    (tmp_path / "postmaster.pid").write_text("4242\n")                # cut short
    assert db_init._running_postmaster(tmp_path) is None


def test_a_server_windows_has_not_ended_or_pg_ctl_that_does_not_run_is_said(tmp_path, monkeypatch):
    """On Windows the binaries are free only at the server's end: pg_ctl's
    return is not enough."""
    psutil = pytest.importorskip("psutil")
    monkeypatch.setattr(db_init, "get_pg_data_dir", lambda: tmp_path)
    monkeypatch.setattr(db_init, "IS_WINDOWS", True)

    def still_running(timeout):
        raise psutil.TimeoutExpired(timeout, 4242)

    monkeypatch.setattr(db_init, "_running_postmaster",
                        lambda data_dir: types.SimpleNamespace(pid=4242, wait=still_running))
    monkeypatch.setattr(db_init, "_run_pg_cmd",
                        lambda cmd, env=None, timeout=60: types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert db_init._stop_on_data_dir(tmp_path / "bin") == (
        "PostgreSQL could not be updated: the database's server did not stop (PID 4242 still runs)")

    def no_pg_ctl(cmd, env=None, timeout=60):
        raise FileNotFoundError(2, "No such file or directory", cmd[0])

    monkeypatch.setattr(db_init, "_run_pg_cmd", no_pg_ctl)
    assert db_init._stop_on_data_dir(tmp_path / "bin").startswith(
        "PostgreSQL could not be updated: the database's server did not stop ([Errno 2] No such file")


def test_windows_takes_its_zip_by_its_parts_with_pgvector_in_the_new_tree(node, tmp_path, monkeypatch):
    """Windows' tree is EDB's zip but pgAdmin and the rest; pgvector and
    Microsoft's C++ runtime are not in it, so both are put into the new tree
    before the swap (a node never runs a tree without them), and the record
    keys the zip and pgvector."""
    monkeypatch.setattr(db_init, "IS_WINDOWS", True)
    vc_redist_fakes.pin(monkeypatch, tmp_path)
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
    swapped_in = []
    swap = db_init._swap
    monkeypatch.setattr(db_init, "_swap", lambda pgsql, staging, retired: (
        swapped_in.append(sorted(p.name for p in (staging / "pgsql" / "bin").iterdir())),
        swap(pgsql, staging, retired))[1])

    assert db_init.ensure_postgres() is None
    assert swapped_in == [["msvcp140.dll", "pg_ctl.exe", "vcruntime140.dll", "vcruntime140_1.dll"]]
    pgsql = node.root / "pgsql"
    assert sorted(p.relative_to(pgsql).as_posix() for p in pgsql.rglob("*") if p.is_file()) == [
        "ARTIFACT", "bin/msvcp140.dll", "bin/pg_ctl.exe", "bin/vcruntime140.dll", "bin/vcruntime140_1.dll",
        "lib/libpq.dll", "lib/vector.dll", "share/extension/plpgsql.control", "share/extension/vector.control"]
    assert (pgsql / "ARTIFACT").read_text() == (f"pgvector {vector_pin.sha256}\n"
                                                f"postgresql {edb_pin.sha256}\n")
    assert sorted(p.name for p in node.root.iterdir()) == ["pgsql", "vc-redist"]
    assert (pgsql / "bin" / "msvcp140.dll").read_bytes() == vc_redist_fakes.dlls()["msvcp140.dll"]
    monkeypatch.setattr(db_init, "fetch", lambda *a, **k: pytest.fail("fetched again"))
    monkeypatch.setattr(vc_runtime, "fetch", lambda *a, **k: pytest.fail("fetched again"))
    assert db_init.ensure_postgres() is None and db_init.ensure_pgvector_windows() is None


def test_windows_pgvector_that_does_not_download_keeps_the_staged_server_tree(node, tmp_path, monkeypatch):
    """pgvector not had for the new tree: the node starts on its own, and the
    next start puts pgvector into the staged tree, EDB's zip not fetched
    again."""
    monkeypatch.setattr(db_init, "IS_WINDOWS", True)
    vc_redist_fakes.pin(monkeypatch, tmp_path)
    edb = tmp_path / "edb.zip"
    with zipfile.ZipFile(edb, "w") as zf:
        zf.writestr("pgsql/bin/pg_ctl.exe", b"pg_ctl (PostgreSQL) 18.7\n")
        zf.writestr("pgsql/lib/libpq.dll", b"MZ")
    edb_pin = pinned(monkeypatch, "postgresql", edb)
    monkeypatch.setitem(downloads.ARTIFACTS, "pgvector", Artifact((tmp_path / "gone.zip").as_uri(), "1" * 64))
    old_tree(node.root)
    (node.root / "pgsql" / "bin" / "pg_ctl.exe").write_text("pg_ctl (PostgreSQL) 18.4\n")
    (node.root / "pgsql" / "share" / "extension").mkdir(parents=True)
    (node.root / "pgsql" / "share" / "extension" / "vector.control").write_text("default_version = '0.8.0'")

    assert db_init.ensure_postgres() is None
    assert (node.root / "pgsql" / "bin" / "pg_ctl.exe").read_text() == "pg_ctl (PostgreSQL) 18.4\n"
    assert (node.root / "pgsql.new" / "pgsql" / "ARTIFACT").read_text() == f"postgresql {edb_pin.sha256}\n"

    vector = tmp_path / "pgvector.zip"
    with zipfile.ZipFile(vector, "w") as zf:
        zf.writestr("pgvector/lib/vector.dll", b"MZ")
        zf.writestr("pgvector/share/extension/vector.control", b"default_version = '0.8.1'")
    vector_pin = pinned(monkeypatch, "pgvector", vector)
    fetched = []
    fetch = db_init.fetch
    monkeypatch.setattr(db_init, "fetch", lambda name, *a, **k: (fetched.append(name), fetch(name, *a, **k))[1])
    assert db_init.ensure_postgres() is None
    assert fetched == ["pgvector"]
    assert (node.root / "pgsql" / "bin" / "pg_ctl.exe").read_text() == "pg_ctl (PostgreSQL) 18.7\n"
    assert (node.root / "pgsql" / "ARTIFACT").read_text() == (f"pgvector {vector_pin.sha256}\n"
                                                              f"postgresql {edb_pin.sha256}\n")


def test_windows_takes_pgvectors_new_pin_into_the_tree_it_runs(node, tmp_path, monkeypatch):
    """A release that pins another pgvector build and the same server: the
    build goes into the tree in place; one that cannot be fetched leaves the
    tree's own while there is one."""
    monkeypatch.setattr(db_init, "IS_WINDOWS", True)
    pgsql = node.root / "pgsql"
    (pgsql / "share" / "extension").mkdir(parents=True)
    (pgsql / "lib").mkdir()
    (pgsql / "share" / "extension" / "vector.control").write_text("default_version = '0.8.0'")
    (pgsql / "ARTIFACT").write_text("pgvector " + "0" * 64 + "\n")
    monkeypatch.setitem(downloads.ARTIFACTS, "pgvector", Artifact((tmp_path / "gone.zip").as_uri(), "1" * 64))
    assert db_init.ensure_pgvector_windows() is None
    assert (pgsql / "ARTIFACT").read_text() == "pgvector " + "0" * 64 + "\n"

    vector = tmp_path / "pgvector.zip"
    with zipfile.ZipFile(vector, "w") as zf:
        zf.writestr("pgvector/lib/vector.dll", b"MZ")
        zf.writestr("pgvector/share/extension/vector.control", b"default_version = '0.8.1'")
    vector_pin = pinned(monkeypatch, "pgvector", vector)
    assert db_init.ensure_pgvector_windows() is None
    assert (pgsql / "ARTIFACT").read_text() == f"pgvector {vector_pin.sha256}\n"
    assert (pgsql / "share" / "extension" / "vector.control").read_text() == "default_version = '0.8.1'"

    (pgsql / "share" / "extension" / "vector.control").unlink()
    (pgsql / "ARTIFACT").write_text("")
    monkeypatch.setitem(downloads.ARTIFACTS, "pgvector", Artifact((tmp_path / "gone.zip").as_uri(), "1" * 64))
    assert db_init.ensure_pgvector_windows().startswith("pgvector, the database's search extension, did not "
                                                         "download (")


def test_windows_gives_the_tree_in_place_microsofts_runtime_at_every_start(node, tmp_path, monkeypatch):
    """A node a release before WIN-VCRT-1 installed has the pin's tree and
    no runtime in it: the next start places it, EDB's zip not fetched
    again; a DLL removed since is put back from the copy kept beside the
    tree."""
    monkeypatch.setattr(db_init, "IS_WINDOWS", True)
    vc_redist_fakes.pin(monkeypatch, tmp_path)
    pgsql = node.root / "pgsql"
    (pgsql / "bin").mkdir(parents=True)
    (pgsql / "bin" / "initdb.exe").write_bytes(b"MZ")
    (pgsql / "ARTIFACT").write_text(f"postgresql {downloads.ARTIFACTS['postgresql'].sha256}\n")
    monkeypatch.setattr(db_init, "fetch", lambda *a, **k: pytest.fail("PostgreSQL fetched again"))

    said = []
    assert db_init.ensure_postgres(said.append) is None
    assert said == [vc_runtime.DOWNLOADING]
    assert sorted(p.name for p in (pgsql / "bin").iterdir()) == [
        "initdb.exe", "msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"]

    (pgsql / "bin" / "vcruntime140_1.dll").unlink()
    monkeypatch.setattr(vc_runtime, "fetch", lambda *a, **k: pytest.fail("the package fetched again"))
    assert db_init.ensure_postgres(said.append) is None
    assert said == [vc_runtime.DOWNLOADING]
    assert (pgsql / "bin" / "vcruntime140_1.dll").read_bytes() == vc_redist_fakes.dlls()["vcruntime140_1.dll"]


def test_windows_without_the_runtime_and_no_way_to_have_it_starts_only_on_the_machines_own(
        node, tmp_path, monkeypatch, caplog):
    """A node a release before WIN-VCRT-1 installed, offline at its next
    start: no runtime beside its tree. On a Windows with Microsoft's
    redistributable its server loads that, so it starts, said; on one
    without, the loader ends it with DLL_NOT_FOUND and the start stops with
    the download's line. A tree that holds the DLLs runs on them."""
    monkeypatch.setattr(db_init, "IS_WINDOWS", True)
    vc_redist_fakes.unreachable(monkeypatch, tmp_path)
    pgsql = node.root / "pgsql"
    (pgsql / "bin").mkdir(parents=True)
    (pgsql / "bin" / "postgres.exe").write_bytes(b"MZ")
    (pgsql / "ARTIFACT").write_text(f"postgresql {downloads.ARTIFACTS['postgresql'].sha256}\n")
    ran = []
    status = {"postgres.exe": db_init.DLL_NOT_FOUND}
    monkeypatch.setattr(db_init, "_run_pg_cmd", lambda cmd, env=None, timeout=60: (
        ran.append(cmd), types.SimpleNamespace(returncode=status[Path(cmd[0]).name], stdout="", stderr=""))[1])

    said = db_init.ensure_postgres()
    assert said.startswith("PostgreSQL, the database, did not download (Microsoft's C++ runtime: ")
    assert said.endswith("). Sautium cannot start without it: check the internet connection, then press "
                         "Try Again.")
    assert ran == [[str(pgsql / "bin" / "postgres.exe"), "--version"]]

    status["postgres.exe"] = 0
    assert db_init.ensure_postgres() is None
    assert "this start runs on the machine's own" in caplog.text

    status["postgres.exe"] = db_init.DLL_NOT_FOUND
    for name in vc_runtime.POSTGRESQL:
        (pgsql / "bin" / name).write_bytes(b"MZ an earlier pin's")
    assert db_init.ensure_postgres() is None


def test_windows_keeps_a_new_tree_whose_runtime_cannot_be_had_out_of_the_node(node, tmp_path, monkeypatch):
    """A new tree without the runtime is not swapped in, even where its
    server would load the machine's own (a staged tree is never judged by
    its programs: PATH names the tree in place, whose copies the loader
    would find); the node starts on its tree, which loads the machine's."""
    monkeypatch.setattr(db_init, "IS_WINDOWS", True)
    edb = tmp_path / "edb.zip"
    with zipfile.ZipFile(edb, "w") as zf:
        zf.writestr("pgsql/bin/pg_ctl.exe", b"pg_ctl (PostgreSQL) 18.7\n")
        zf.writestr("pgsql/bin/postgres.exe", b"postgres (PostgreSQL) 18.7\n")
        zf.writestr("pgsql/lib/libpq.dll", b"MZ")
    edb_pin = pinned(monkeypatch, "postgresql", edb)
    vector = tmp_path / "pgvector.zip"
    with zipfile.ZipFile(vector, "w") as zf:
        zf.writestr("pgvector/lib/vector.dll", b"MZ")
        zf.writestr("pgvector/share/extension/vector.control", b"default_version = '0.8.1'")
    pinned(monkeypatch, "pgvector", vector)
    vc_redist_fakes.unreachable(monkeypatch, tmp_path)
    old_tree(node.root)
    (node.root / "pgsql" / "bin" / "pg_ctl.exe").write_text("pg_ctl (PostgreSQL) 18.4\n")
    (node.root / "pgsql" / "bin" / "postgres.exe").write_text("postgres (PostgreSQL) 18.4\n")

    assert db_init.ensure_postgres() is None
    assert (node.root / "pgsql" / "bin" / "pg_ctl.exe").read_text() == "pg_ctl (PostgreSQL) 18.4\n"
    assert node.pg_ctl.calls == []
    staged = node.root / "pgsql.new" / "pgsql"
    assert (staged / "ARTIFACT").read_text() == (f"pgvector {downloads.ARTIFACTS['pgvector'].sha256}\n"
                                                 f"postgresql {edb_pin.sha256}\n")
    assert not (staged / "bin" / "msvcp140.dll").exists()

    vc_redist_fakes.pin(monkeypatch, tmp_path)
    assert db_init.ensure_postgres() is None
    assert (node.root / "pgsql" / "bin" / "pg_ctl.exe").read_text() == "pg_ctl (PostgreSQL) 18.7\n"
    assert (node.root / "pgsql" / "bin" / "msvcp140.dll").read_bytes() == vc_redist_fakes.dlls()["msvcp140.dll"]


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
    """initdb as initialize_cluster runs it: a cluster in the folder it is
    given (PG_VERSION first, global/pg_control last, as initdb writes them),
    or a failure, or no end."""

    def __init__(self, fails=False, hangs=False):
        self.fails, self.hangs, self.ran = fails, hangs, []

    def __call__(self, cmd, env=None, timeout=60):
        self.ran.append(cmd)
        data = Path(cmd[cmd.index("-D") + 1])
        if self.fails:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="initdb: error: invalid locale settings")
        data.mkdir(parents=True, exist_ok=True)
        (data / "PG_VERSION").write_text("18\n")
        if self.hangs:
            raise subprocess.TimeoutExpired(cmd, timeout)
        (data / "global").mkdir()
        (data / "global" / "pg_control").write_bytes(b"18's")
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
    assert cluster.initdb.ran[0][cluster.initdb.ran[0].index("-D") + 1] == str(cluster.data) + ".initdb"
    conf = (cluster.data / "postgresql.conf").read_text()
    assert "\nhnsw.iterative_scan = off\n" in conf
    assert sorted(p.name for p in cluster.data.parent.iterdir()) == ["pgdata"]

    assert db_init.initialize_cluster("pw") is None
    assert len(cluster.initdb.ran) == 1


def test_a_cluster_of_another_major_is_refused_and_left_as_it_is(cluster):
    (cluster.data / "global").mkdir(parents=True)
    (cluster.data / "global" / "pg_control").write_bytes(b"17's")
    (cluster.data / "PG_VERSION").write_text("17\n")
    (cluster.data / "base").mkdir()
    (cluster.data / "base" / "1").write_text("the node's rows")
    said = db_init.initialize_cluster("pw")
    assert said == ("The database didn't start: its folder is from PostgreSQL 17, and this Sautium runs "
                    f"PostgreSQL 18. Nothing was changed: the folder ({cluster.data}) is kept as it is.")
    assert cluster.initdb.ran == []
    assert (cluster.data / "base" / "1").read_text() == "the node's rows"
    assert sorted(p.name for p in cluster.data.parent.iterdir()) == ["pgdata"]


def test_a_cluster_whose_major_cannot_be_read_is_refused_and_left_as_it_is(cluster):
    (cluster.data / "global").mkdir(parents=True)
    (cluster.data / "global" / "pg_control").write_bytes(b"a cluster's")
    said = db_init.initialize_cluster("pw")
    assert said == ("The database didn't start: the PostgreSQL version of its folder could not be read. "
                    f"Nothing was changed: the folder ({cluster.data}) is kept as it is.")
    assert cluster.initdb.ran == [] and sorted(p.name for p in cluster.data.parent.iterdir()) == ["pgdata"]


def test_a_folder_that_is_no_cluster_is_moved_aside_and_said(cluster):
    """What an initdb an earlier release cut short left: PG_VERSION and no
    global/pg_control."""
    cluster.data.mkdir(parents=True)
    (cluster.data / "PG_VERSION").write_text("18\n")
    (cluster.data / "base").mkdir()
    notes, said = [], []
    assert db_init.initialize_cluster("pw", progress_cb=said.append, notes=notes) is None
    [aside] = [p for p in cluster.data.parent.iterdir() if p.name != "pgdata"]
    assert aside.name.startswith("pgdata.incomplete-") and (aside / "base").is_dir()
    line = f"The database folder was incomplete: it was moved aside to {aside}, and a new database was made."
    assert notes == [line] and said[0] == line
    assert (cluster.data / "global" / "pg_control").exists() and len(cluster.initdb.ran) == 1


def test_the_folder_moved_aside_is_said_even_when_the_new_cluster_is_not_made(cluster, monkeypatch):
    """The move is done before initdb runs: a start that stops after it says
    where the folder went, since the next finds none to move."""
    cluster.data.mkdir(parents=True)
    (cluster.data / "PG_VERSION").write_text("18\n")
    monkeypatch.setattr(db_init, "_run_pg_cmd", InitDb(fails=True))
    notes = []
    assert db_init.initialize_cluster("pw", notes=notes).startswith("The database could not be created (initdb)")
    [aside] = [p for p in cluster.data.parent.iterdir() if p.name.startswith("pgdata.incomplete-")]
    assert notes == [f"The database folder was incomplete: it was moved aside to {aside}, and a new database "
                     "was made."]


def test_a_new_cluster_that_cannot_take_the_folders_place_says_so_and_the_next_start_makes_it(
        cluster, monkeypatch):
    replace = os.replace

    def held(src, dst):
        if Path(src).name == "pgdata.initdb":
            raise PermissionError(13, "The process cannot access the file", str(src))
        replace(src, dst)

    monkeypatch.setattr(db_init.os, "replace", held)
    said = db_init.initialize_cluster("pw")
    assert said.startswith("The database could not be created: [Errno 13] ")
    assert said.endswith(". Close what uses it, then press Try Again.")
    assert not cluster.data.exists() and not (cluster.data.parent / ".pwfile").exists()

    monkeypatch.setattr(db_init.os, "replace", replace)
    assert db_init.initialize_cluster("pw") is None
    assert sorted(p.name for p in cluster.data.parent.iterdir()) == ["pgdata"]
    assert len(cluster.initdb.ran) == 2


def test_a_folder_that_cannot_be_moved_aside_says_so(cluster, monkeypatch):
    cluster.data.mkdir(parents=True)
    (cluster.data / "PG_VERSION").write_text("18\n")

    def held(src, dst):
        raise PermissionError(13, "The process cannot access the file", str(src))

    monkeypatch.setattr(db_init.os, "replace", held)
    said = db_init.initialize_cluster("pw")
    assert said.startswith("The database folder was incomplete and could not be moved aside ([Errno 13] ")
    assert said.endswith("). Close what uses it, then press Try Again.")
    assert cluster.initdb.ran == [] and (cluster.data / "PG_VERSION").exists()


def test_an_initdb_that_fails_or_does_not_end_leaves_no_data_folder_and_the_next_start_makes_one(
        cluster, monkeypatch):
    cluster.data.mkdir(parents=True)
    monkeypatch.setattr(db_init, "_run_pg_cmd", InitDb(fails=True))
    said = db_init.initialize_cluster("pw")
    assert said == "The database could not be created (initdb): initdb: error: invalid locale settings"
    assert sorted(p.name for p in cluster.data.parent.iterdir()) == ["pgdata"]

    monkeypatch.setattr(db_init, "_run_pg_cmd", InitDb(hangs=True))
    said = db_init.initialize_cluster("pw")
    assert said == "The database could not be created (initdb): initdb did not finish in 300 s"
    assert not (cluster.data / "PG_VERSION").exists()               # the cut one is initdb's folder alone
    assert not (cluster.data.parent / ".pwfile").exists()

    monkeypatch.setattr(db_init, "_run_pg_cmd", cluster.initdb)
    assert db_init.initialize_cluster("pw") is None
    assert (cluster.data / "global" / "pg_control").exists()
    assert sorted(p.name for p in cluster.data.parent.iterdir()) == ["pgdata"]


def test_an_initdb_windows_could_not_load_says_so(cluster, monkeypatch):
    """A DLL initdb imports is missing: the loader ends it with
    STATUS_DLL_NOT_FOUND before it writes a word (no dialog under the
    launcher's error mode), and the line names that, not "Unknown error"."""
    monkeypatch.setattr(db_init, "_run_pg_cmd",
                        lambda cmd, env=None, timeout=60: types.SimpleNamespace(returncode=0xC0000135, stdout="",
                                                                                stderr=""))
    assert db_init.initialize_cluster("pw") == ("The database could not be created (initdb): a library it needs "
                                                "was not found (0xC0000135)")
    assert not cluster.data.exists()


# -- a power cut (POWER-CUT-1) ------------------------------------------------------------

def test_a_power_cut_as_the_record_appears_leaves_a_whole_tree(node, tmp_path, monkeypatch):
    """The record named what the disk did not have yet: the tree came back
    full of zeros, and every start after took it for this release's (until
    2026-12-29)."""
    pinned(monkeypatch, node.name, tar_xz(tmp_path / "big.tar.xz", {
        "pgsql/bin/postgres": b"18.7" * 5000, "pgsql/bin/pg_ctl": b"pg_ctl (PostgreSQL) 18.7\n",
        "pgsql/share/postgresql/extension/vector.control": b"default_version = '1.0.0'\n"}))
    disk = Disk(monkeypatch)
    disk.dies_at = db_init.TREE_RECORD
    with pytest.raises(PowerCut):
        db_init.ensure_postgres()
    disk.comes_back(node.root)
    assert db_init.ensure_postgres() is None
    assert (node.root / "pgsql" / "bin" / "postgres").read_bytes() == b"18.7" * 5000


def test_a_power_cut_after_windows_pgvector_leaves_it_whole(node, tmp_path, monkeypatch):
    monkeypatch.setattr(db_init, "IS_WINDOWS", True)
    old_tree(node.root)
    (node.root / "pgsql" / "lib").mkdir()
    vector = tmp_path / "pgvector.zip"
    with zipfile.ZipFile(vector, "w") as zf:
        zf.writestr("pgvector/lib/vector.dll", b"MZ" * 5000)
        zf.writestr("pgvector/share/extension/vector--0.8.1.sql", b"-- sql\n" * 500)
        zf.writestr("pgvector/share/extension/vector.control", b"default_version = '0.8.1'")
    pinned(monkeypatch, "pgvector", vector)
    disk = Disk(monkeypatch)
    assert db_init._install_pgvector_windows(node.root / "pgsql", None) is None
    assert disk.unwritten(node.root / "pgsql") == []


def test_a_new_clusters_settings_are_on_the_disk_before_it_has_its_name(cluster, monkeypatch):
    """The server starts on neither file full of zeros, and no start made
    them again (until 2026-12-29)."""
    run = cluster.initdb.__call__

    def initdb(cmd, env=None, timeout=60):
        done = run(cmd, env, timeout)
        (Path(cmd[cmd.index("-D") + 1]) / "postgresql.conf").write_text("# initdb's\n" * 2000)
        return done
    monkeypatch.setattr(db_init, "_run_pg_cmd", initdb)
    monkeypatch.setattr("tests.power_cut.IN_ITS_RECORD", 0)
    disk = Disk(monkeypatch)
    disk.dies_at = cluster.data.name
    with pytest.raises(PowerCut):
        db_init.initialize_cluster("pw")
    disk.comes_back(cluster.data)
    assert "hnsw.iterative_scan" in (cluster.data / "postgresql.conf").read_text()
    assert "127.0.0.1/32" in (cluster.data / "pg_hba.conf").read_text()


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
