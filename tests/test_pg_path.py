"""A folder's name as PostgreSQL's programs on Windows can take it
(desktop/pg_path): ASCII alone, whatever the person's account is called.

They read a path in the machine's code page, and initdb hands the server its
own folder as text the server reads as UTF-8: with one letter past ASCII in
the user's folder no database was ever made (seen on a real Windows,
2026-12-25, with PostgreSQL 18.7). So every program of PostgreSQL's the
launcher runs, and every folder it gives one, goes by the short name of the
disk or by a junction; where neither can be had, the start says so before it
downloads anything.

Windows is a stand-in here: the short name and the junction are symlinks, and
the programs record their words. The real ones are run by hand, on a real
Windows."""

import os
import subprocess
import types
from pathlib import Path

import pytest

from desktop import config_manager, db_init, downloads, pg_path, utils

HOMES = ("Ольга О'Ніл", "Όλγα 日本", "José")


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(pg_path, "sys", types.SimpleNamespace(platform="win32"))


@pytest.fixture(params=HOMES)
def node(request, tmp_path, monkeypatch, windows):
    """An installation in a home of that name: its programs, its data folder
    and the words of every program of PostgreSQL's that ran."""
    data_dir = tmp_path / request.param / "AppData" / "Local" / "Sautium"
    bin_dir = data_dir / "app" / "pgsql" / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("pg_ctl", "initdb", "pg_dump", "pg_restore"):
        (bin_dir / name).write_text("")
    monkeypatch.setattr(utils, "get_project_root", lambda: data_dir / "app")
    monkeypatch.setattr(config_manager, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(db_init, "get_pg_data_dir", lambda: data_dir / "pgdata")
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "ProgramData"))
    (tmp_path / "ProgramData").mkdir()
    ran = []

    def run(cmd, **kwargs):
        ran.append(list(cmd))
        if Path(cmd[0]).name == "initdb":
            made = Path(cmd[cmd.index("-D") + 1])
            (made / "global").mkdir(parents=True)
            (made / "global" / "pg_control").write_bytes(b"\0")
            (made / "PG_VERSION").write_text(f"{db_init.EXPECTED_PG_MAJOR}\n")
            (made / "postgresql.conf").write_text("")
            assert Path(next(w for w in cmd if w.startswith("--pwfile="))[9:]).read_text() == "a-password"
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def popen(cmd, **kwargs):
        ran.append(list(cmd))
        (Path(cmd[cmd.index("-l") + 1])).write_text("up")
        return types.SimpleNamespace(wait=lambda timeout: 0, kill=lambda: None)

    monkeypatch.setattr(db_init, "subprocess", types.SimpleNamespace(
        run=run, Popen=popen, DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired,
        CompletedProcess=subprocess.CompletedProcess))
    return types.SimpleNamespace(data_dir=data_dir, ran=ran, root=tmp_path)


@pytest.fixture
def short_names(node, monkeypatch):
    """A disk that keeps short names beside the long, as Windows' own does."""
    home = next(p for p in node.root.iterdir() if not p.name.isascii())
    (node.root / "7D52~1").symlink_to(home)
    monkeypatch.setattr(pg_path, "_short", lambda path: node.root / "7D52~1" / path.relative_to(home))


@pytest.fixture
def junctions(monkeypatch):
    """A disk that keeps none."""
    made = []

    def create(target, link):
        made.append((target, link))
        os.symlink(target, link)

    monkeypatch.setattr(pg_path, "_short", lambda path: path)
    monkeypatch.setattr(pg_path, "_own_folder", lambda folder: folder.mkdir(mode=0o700))
    monkeypatch.setitem(__import__("sys").modules, "_winapi", types.SimpleNamespace(CreateJunction=create))
    return made


@pytest.mark.parametrize("road", ["short_names", "junctions"])
def test_no_program_of_postgresql_is_given_a_letter_past_ascii(node, road, request):
    request.getfixturevalue(road)
    assert db_init.data_folder_refusal() is None
    assert db_init.initialize_cluster("a-password") is None
    assert (node.data_dir / "pgdata" / "global" / "pg_control").exists()    # the same folder by either name
    db_init.start_postgres(port=15432)
    assert db_init._pg_ctl_stop(db_init.get_pg_bin_dir(), node.data_dir / "pgdata") is None
    assert (node.data_dir / "pgdata" / "server.log").read_text() == "up"
    names = [Path(cmd[0]).name for cmd in node.ran]
    assert names == ["initdb", "pg_ctl", "pg_ctl"]
    under_test = str(node.root)
    for cmd in node.ran:
        assert all(word.replace(under_test, "").isascii() for word in cmd), cmd
    assert db_init._get_pg_env()["PATH"].split(os.pathsep)[0].replace(under_test, "").isascii()
    # pg_dump's and pg_restore's folder: backend.env's PG_BIN and the window's own restore
    assert config_manager._pg_bin_dir().replace(under_test, "").isascii()


def test_the_server_is_known_by_either_name(node, short_names, monkeypatch):
    """One started before this release, under a page that took the name, runs
    by the folder's own: a second beside it would be refused by its files."""
    data = node.data_dir / "pgdata"
    for name in (data, pg_path.for_postgres(data)):
        server = types.SimpleNamespace(cmdline=lambda name=name: ["postgres", "-D", str(name)])
        assert db_init._started_on(server, data)
    assert not db_init._started_on(types.SimpleNamespace(cmdline=lambda: ["postgres", "-D", "/other"]), data)


def test_one_junction_serves_every_start(node, junctions):
    first = pg_path.for_postgres(node.data_dir / "pgdata")
    assert pg_path.for_postgres(node.data_dir / "pgdata") == first
    assert pg_path.for_postgres(node.data_dir / "app" / "pgsql") == first.parent / "app" / "pgsql"
    assert len(junctions) == 1
    folder = first.parent.parent
    assert folder.parent == node.root / "ProgramData" and folder.stat().st_mode & 0o777 == 0o700
    # led elsewhere, or gone with its folder: another is made
    first.parent.unlink()
    first.parent.symlink_to(node.root)
    assert pg_path.for_postgres(node.data_dir / "pgdata") != first
    assert len(junctions) == 2


@pytest.mark.parametrize("trouble", ["denied", "zeroes"])
def test_a_junction_of_no_use_is_replaced(node, junctions, monkeypatch, trouble):
    """One made by a start "as administrator", or for another account, answers
    "access denied" (seen on a real Windows, 2026-12-25), and every start
    ended there. A power cut leaves its record as zeroes."""
    held = pg_path.for_postgres(node.data_dir / "pgdata").parent
    if trouble == "zeroes":
        (node.data_dir / pg_path.LINK).write_bytes(bytes(40))
    real = os.stat

    def stat(path, *args, **how):
        if trouble == "denied" and str(path) == str(held):
            raise PermissionError(13, "Access is denied", str(path))
        return real(path, *args, **how)
    monkeypatch.setattr(os, "stat", stat)
    assert db_init.data_folder_refusal() is None
    again = pg_path.for_postgres(node.data_dir / "pgdata").parent
    assert again != held and len(junctions) == 2


def test_the_junctions_folder_names_the_account_itself():
    """A start with an administrator's full rights makes what the
    Administrators own, and PostgreSQL's programs lay those rights down: with
    the owner in the account's place no database was made (Windows Sandbox,
    0.3.23, 2026-12-27)."""
    assert pg_path._only("S-1-5-21-1-2-3-1001") == (
        "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;S-1-5-21-1-2-3-1001)")


def test_a_folder_with_no_such_name_is_said_before_any_download(node, monkeypatch):
    def refused(target, link):
        raise OSError(1, "Incorrect function")
    monkeypatch.setattr(pg_path, "_short", lambda path: path)
    monkeypatch.setattr(pg_path, "_own_folder", lambda folder: folder.mkdir(mode=0o700))
    monkeypatch.setitem(__import__("sys").modules, "_winapi", types.SimpleNamespace(CreateJunction=refused))
    monkeypatch.setattr(db_init, "fetch", lambda *a, **k: pytest.fail("downloaded"))
    monkeypatch.setattr(downloads, "fetch", lambda *a, **k: pytest.fail("downloaded"))
    said = db_init.ensure_postgres()
    assert str(node.data_dir / "pgdata") in said and "Incorrect function" in said and "Nothing was downloaded" in said
    assert node.ran == []


def test_a_name_in_ascii_or_another_system_is_left_alone(monkeypatch, windows):
    monkeypatch.setattr(pg_path, "_short", lambda path: pytest.fail("asked"))
    assert pg_path.for_postgres(Path("C:/Users/Mary Ann/pgdata")) == Path("C:/Users/Mary Ann/pgdata")
    monkeypatch.undo()
    assert pg_path.for_postgres(Path("/home/Ольга/pgdata")) == Path("/home/Ольга/pgdata")
