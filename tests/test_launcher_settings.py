"""The launcher's settings file (desktop/config_manager): written whole or not
at all, and one that is there and does not read never replaced nor taken for a
first run (B-580 E2). The settings come back from the last start's backend.env,
the server's own word settling which password is the database's
(db_init.settle_password, on a real PostgreSQL — skipped without one)."""

import errno
import json
import os
import secrets
import socket
import stat
import types
from pathlib import Path

import psycopg2
import pytest

from desktop import config_manager, db_init
from desktop.config_manager import SettingsError

posix = pytest.mark.skipif(os.name != "posix", reason="modes are POSIX's")


@pytest.fixture
def node(tmp_path, monkeypatch):
    """A launcher's folders, empty."""
    for name in ("XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.setenv(name, str(tmp_path / "config"))
    for name in ("XDG_DATA_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / "data"))
    return tmp_path


def _made_cluster() -> None:
    control = db_init.get_pg_data_dir() / "global" / "pg_control"
    control.parent.mkdir(parents=True)
    control.write_bytes(b"control")


def _a_life(**settings) -> dict:
    """A node that has started once: its settings saved, its cluster made, the
    environment of that start written."""
    config = config_manager._deep_merge(config_manager.load_config(), {
        "first_run_complete": True, "music_path": "D:\\Music", "provider": "openai",
        "api_keys": {"openai": "sk-throwaway"}, "ports": {"postgres": 15999, "web": 18123, "media": 8899},
        "p2p": {"manual_peers": ["203.0.113.7:8801"], "docker_ports": []},
        "mb_slice": {"serve": False}, "lb_slice": {"fetch": False}, **settings})
    config_manager.save_config(config)
    _made_cluster()
    config_manager.generate_env_file(config, config_manager.backend_env_path())
    return config


def _kept() -> list:
    folder = config_manager.get_config_dir()
    return sorted(p for p in folder.iterdir() if p.name != "config.json")


def _config_bytes() -> bytes:
    return config_manager.get_config_path().read_bytes()


# --- the write -------------------------------------------------------------

@pytest.mark.parametrize("step", ["write", "sync", "replace"])
def test_a_save_cut_at_any_step_leaves_the_settings_that_were_there(node, monkeypatch, step):
    config_manager.save_config({"postgres_password": "kept"})
    before = _config_bytes()

    def no(*a, **k):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    class Full:
        def __init__(self, fd, mode):
            self.f = real_fdopen(fd, mode)
        def __enter__(self):
            return self
        def __exit__(self, *a):
            self.f.close()
        def write(self, data):
            self.f.write(data[:3])
            self.f.flush()
            no()

    real_fdopen = os.fdopen
    if step == "write":
        monkeypatch.setattr(config_manager.os, "fdopen", Full)
    elif step == "sync":
        monkeypatch.setattr(config_manager, "sync_file", no)
    else:
        monkeypatch.setattr(config_manager.os, "replace", no)
    with pytest.raises(SettingsError) as said:
        config_manager.save_config({"postgres_password": "another"})
    path = config_manager.get_config_path()
    assert str(said.value) == ("The settings could not be saved: No space left on device. The file is as it "
                               f"was: {path}.")
    assert _config_bytes() == before and _kept() == []


@posix
def test_the_files_that_hold_the_password_are_their_owners_alone(node):
    config = _a_life()
    path = config_manager.get_config_path()
    for f in (path, config_manager.backend_env_path()):
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    # One an earlier release wrote with the umask's mode
    before = _config_bytes()
    path.chmod(0o644)
    assert config_manager.load_config() == config
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and _config_bytes() == before


# --- a file that is there and does not read ---------------------------------

def test_a_full_disk_names_the_file_it_had_no_room_for(tmp_path, monkeypatch):
    """The system's own error for it names none, and a person cannot act on that."""
    def full(_fd):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(config_manager, "sync_file", full)
    with pytest.raises(OSError) as said:
        config_manager.write_whole(tmp_path / "a.json", b"{}")
    assert said.value.filename == str(tmp_path / "a.json") and list(tmp_path.iterdir()) == []


def test_a_file_that_refuses_to_be_read_stops_the_start_and_is_not_touched(node, monkeypatch):
    _a_life()
    before, path = _config_bytes(), config_manager.get_config_path()
    read = Path.read_bytes

    def refused(self):
        if self == path:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return read(self)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_bytes", refused)
        with pytest.raises(SettingsError) as said:
            config_manager.load_config()
    assert str(said.value) == (
        f"Sautium could not read its settings file: {path} (Permission denied). Nothing was changed. Another "
        "program may be holding it: close it, or restart the computer, and start Sautium again.")
    assert _config_bytes() == before and _kept() == []


DAMAGED = {"empty": b"", "cut": b'{\n  "version": 1,\n  "music_pa', "zeros": b"\0" * 400,
           "no text": b"\xff\xfe\x00{", "no settings": b"[1, 2]"}


@pytest.mark.parametrize("damage", DAMAGED.values(), ids=DAMAGED)
def test_a_damaged_file_is_kept_and_its_settings_come_back_whole(node, damage):
    config = _a_life()
    config_manager.get_config_path().write_bytes(damage)
    back = config_manager.load_config()
    [kept] = _kept()
    assert kept.name.startswith("config.json.damaged-") and kept.read_bytes() == damage
    assert back.pop(config_manager.START_NOTES) == [
        "Sautium's settings file was damaged and was made again. The database's password, the music folder and "
        "the ports are from its last start; look through Settings for the rest. If you had changed that file by "
        f"hand, your changes are in the damaged one: {kept}."]
    assert back == {**config, "codex_available": False}
    # Said until a window shows it, and nothing left to take back
    assert config_manager.load_config()[config_manager.START_NOTES]
    assert _kept() == [kept]


def test_the_environment_of_an_earlier_release_gives_back_what_it_says(node):
    """It names no web port and none of the peer switches, which no screen
    writes: those are at their defaults."""
    config = _a_life()
    env = config_manager.backend_env_path()
    lines = env.read_text(encoding="utf-8").splitlines()
    env.write_text("\n".join(line for line in lines if not line.startswith("SAUTIUM_LAUNCHER_SETTINGS=")),
                   encoding="utf-8")
    config_manager.get_config_path().write_bytes(b"")
    back = config_manager.load_config()
    assert back["postgres_password"] == config["postgres_password"] and back["first_run_complete"] is True
    assert (back["music_path"], back["provider"], back["api_keys"]["openai"]) == (
        "D:\\Music", "openai", "sk-throwaway")
    assert back["ports"] == {**config_manager.DEFAULT_CONFIG["ports"], "postgres": 15999, "media": 8899}
    assert back["p2p"]["listen_port"] == config["p2p"]["listen_port"]
    assert back["mb_slice"] == config_manager.DEFAULT_CONFIG["mb_slice"]


def test_a_node_the_defaults_were_written_over_is_no_first_run(node):
    """What a release before 0.3.20 left of a damaged file: the defaults and a
    password of its own over a database that stands. A lost file is the same."""
    config = _a_life()
    config_manager.save_config({**config_manager.DEFAULT_CONFIG, "postgres_password": "drawn anew"})
    assert config_manager.load_config()["postgres_password"] == config["postgres_password"]
    config_manager.get_config_path().unlink()
    back = config_manager.load_config()
    assert back["postgres_password"] == config["postgres_password"] and back["first_run_complete"] is True
    assert back[config_manager.START_NOTES] == [
        "Sautium's settings file was lost and was made again. The database's password, the music folder and the "
        "ports are from its last start; look through Settings for the rest."]


def test_a_damaged_file_with_no_way_back_stops_the_start_and_stays(node):
    path = config_manager.get_config_path()
    path.write_bytes(b"{")
    with pytest.raises(SettingsError) as said:
        config_manager.load_config()
    assert str(said.value) == (
        f"Sautium's settings file is damaged: {path}. No database of Sautium was found on this computer, so it "
        "can begin anew: move that file to another folder and start Sautium again.")
    _made_cluster()
    with pytest.raises(SettingsError) as said:
        config_manager.load_config()
    assert str(said.value) == (
        f"Sautium's settings file is damaged: {path}. The database's password was in it, and no copy of it is "
        "left on this computer. Nothing was changed: your database is still there. Put back an earlier copy of "
        "that file if you have one.")
    assert path.read_bytes() == b"{" and _kept() == []


@pytest.mark.parametrize("left", [b"POSTGRES_PASSWORD=\xff\xfe\x00", b"POSTGRES_PASSWORD=pw\nSAUTIUM_LAUNCHER_SETTINGS={\"po"],
                         ids=["no text", "cut"])
def test_a_damaged_last_start_is_none(node, left):
    config_manager.backend_env_path().write_bytes(left)
    _made_cluster()
    config_manager.get_config_path().write_bytes(b"{")
    with pytest.raises(SettingsError, match="no copy of it is left on this computer"):
        config_manager.load_config()


def test_a_new_beginning_finds_the_identity_and_the_backups_of_before(node):
    """What the sentence above sends the person to: neither place is named in
    the settings file, so the start after it is moved away has both."""
    from desktop import backup_task, node_identity
    info = node_identity.anonymous_account(node_identity._identity_dir(), "owner", source="wizard")
    backup_task.backup_dir().mkdir()
    (backup_task.backup_dir() / "a.sbk").write_bytes(b"a backup")
    path = config_manager.get_config_path()
    path.write_bytes(b"{")
    with pytest.raises(SettingsError, match="begin anew"):
        config_manager.load_config()
    path.rename(node / "config.json")
    assert config_manager.load_config()["first_run_complete"] is False
    assert node_identity.get_account_info()["invite_code"] == info["invite_code"]
    assert backup_task.latest_backup()["name"] == "a.sbk"


def test_a_first_run_is_one(node):
    config = config_manager.load_config()
    assert config["first_run_complete"] is False and config["postgres_password"]
    # A setup that stopped after its cluster was made, before any start
    _made_cluster()
    assert config_manager.load_config() == config
    assert config_manager.START_NOTES not in config


def test_the_defaults_that_open_the_node_are_these_and_no_screen_closed_them():
    """An environment from before 0.3.20 does not say what these were, and a
    bring-back leaves them at their defaults: no screen writes them, and the
    choice a person makes on one, P2P sharing, is in the database. With it off
    the slices are neither served nor asked for
    (tests/p2p/test_sharing_off_asks_nothing.py), and a sibling node on this
    host (docker_ports) is named on its own word alone
    (tests/p2p/test_lan_beacon_switch.py). A new one belongs in backend.env and
    in a case of its own there. chat_enabled: read by the support report
    alone."""
    defaults = config_manager.DEFAULT_CONFIG
    open_ = {f"{section}.{key}" for section, keys in defaults.items() if isinstance(keys, dict)
             for key, value in keys.items() if value is True or (isinstance(value, list) and value)}
    assert open_ == {"mb_slice.serve", "mb_slice.fetch", "lb_slice.serve", "lb_slice.fetch",
                     "p2p.docker_ports", "p2p.chat_enabled"}
    assert not any(value is True for value in defaults.values())


def test_the_defaults_are_no_nodes_to_write_into(node):
    config_manager.load_config()
    assert config_manager.DEFAULT_CONFIG["p2p"]["listen_port"] is None


def test_every_setting_comes_back_or_is_named_here(node):
    """backend.env is the way back of every setting: one added to the defaults
    is carried by it, or joins what a damaged file takes along."""
    lost = {"version"}
    marks = iter(range(20001, 29999))

    def marked(value, key=""):
        if isinstance(value, dict):
            return {k: marked(v, k) for k, v in value.items()}
        return (not value if isinstance(value, bool) else next(marks) if isinstance(value, int) or "port" in key
                else f"m{next(marks)}")

    config = marked(config_manager.DEFAULT_CONFIG)
    config["claude_code_available"], config["provider"] = True, "claude_code"
    config["first_run_complete"] = True
    env = node / "backend.env"
    config_manager.generate_env_file(config, env)
    back = config_manager._last_start_settings(config_manager.load_env_file(env))
    missing = {k for k, v in config.items() if back.get(k) != v}
    assert missing == lost | {"sync"}          # sync: an empty section nothing reads
    said = env.read_text(encoding="utf-8").split(config_manager.LAUNCHER_SETTINGS)[1]
    assert not any(str(config[k]) in said for k in ("postgres_password",)) and "api_key" not in said


# --- what the person is told ------------------------------------------------

def test_the_words_are_said_as_they_are_where_nothing_started(node, monkeypatch):
    from desktop import __main__ as entry
    shown = []
    monkeypatch.setattr(entry, "_offer_report", lambda d, detail: shown.append(detail))
    entry.cannot_start(SettingsError("Sautium's settings file is damaged: where."))
    entry.cannot_start(ValueError("a bug"))
    assert shown == ["Sautium's settings file is damaged: where.", "ValueError: a bug"]


# --- the password, by the server's word -------------------------------------

@pytest.fixture
def cluster(node, scratch_dsn, monkeypatch):
    """The test server as the launcher's cluster, its administrator a role of
    the test's own. Returns (port, password)."""
    from tests.conftest import PG
    role, password = f"od_admin_{secrets.token_hex(4)}", secrets.token_hex(8)
    admin = psycopg2.connect(scratch_dsn)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f"CREATE ROLE {role} LOGIN PASSWORD %s", (password,))
    connect = psycopg2.connect

    def as_the_launcher(**to):
        assert (to["host"], to["user"]) == (config_manager.LOOPBACK, "postgres")
        return connect(**{**to, "host": PG["host"], "user": role})

    monkeypatch.setattr(db_init.psycopg2, "connect", as_the_launcher)
    monkeypatch.setattr(db_init, "is_postgres_running", lambda: True)
    yield PG["port"], password
    with admin.cursor() as cur:
        cur.execute(f"DROP ROLE {role}")
    admin.close()


def test_a_password_the_server_takes_is_left_alone(cluster):
    port, password = cluster
    config = {"postgres_password": password}
    assert db_init.settle_password(config, port) is None
    assert config == {"postgres_password": password}
    assert not config_manager.get_config_path().exists()


def test_a_refused_password_gives_way_to_the_last_starts(cluster):
    port, password = cluster
    config = _a_life(postgres_password=password)
    config["postgres_password"] = "drawn anew"
    config_manager.save_config(config)
    assert db_init.settle_password(config, port) is None
    saved = config_manager.load_config()
    assert config["postgres_password"] == saved["postgres_password"] == password
    assert saved[config_manager.START_NOTES] == [
        "The database did not take the password in the settings file. The one from the last start fits and was "
        "put back."]


@pytest.mark.parametrize("last", ["another wrong one", None])
def test_a_password_nothing_knows_is_told_from_a_server_that_is_down(cluster, last):
    port, _password = cluster
    config = _a_life(postgres_password=last or "wrong")
    if last is None:
        config_manager.backend_env_path().unlink()
    config["postgres_password"] = "wrong"
    before = _config_bytes()
    assert db_init.settle_password(config, port) == (
        f"PostgreSQL is running, but it refuses the password in {config_manager.get_config_path()}. Your database "
        "is still there and nothing was changed. Put back an earlier copy of that file if you have one.")
    assert _config_bytes() == before


def test_another_server_on_the_port_is_named(cluster, monkeypatch):
    port, _password = cluster
    monkeypatch.setattr(db_init, "is_postgres_running", lambda: False)
    assert db_init.settle_password({"postgres_password": "wrong"}, port) == (
        f"Another PostgreSQL answers on port {port}, not Sautium's. Stop it, or change Sautium's database port, "
        "and start again.")


def test_a_server_gone_since_it_answered_is_said_and_never_in_the_drivers_words(node, monkeypatch):
    """B-596: the set-up's last page, and the window at a start, read
    'connection to server at "127.0.0.1", port 15432 failed: …'."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert db_init.settle_password({"postgres_password": "any"}, port) == "PostgreSQL does not accept connections"
    # gone between its two passwords
    config_manager.save_config({"postgres_password": "the settings'"})
    answers = iter([False, psycopg2.OperationalError("server closed the connection unexpectedly")])

    def takes(_password, _port):
        said = next(answers)
        if isinstance(said, Exception):
            raise said
        return said
    monkeypatch.setattr(db_init, "_takes_password", takes)
    monkeypatch.setattr(db_init, "is_postgres_running", lambda: True)
    monkeypatch.setattr(db_init, "last_start_env", lambda: {"POSTGRES_PASSWORD": "the last start's"})
    assert db_init.settle_password({"postgres_password": "the settings'"}, port) == (
        "PostgreSQL does not accept connections")


def test_the_setup_tells_a_refused_password_from_a_server_that_is_down(node, monkeypatch):
    monkeypatch.setattr(db_init, "IS_WINDOWS", False)
    monkeypatch.setattr(db_init, "IS_MACOS", False)
    monkeypatch.setattr(db_init, "initialize_cluster", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "start_postgres", lambda **k: True)
    monkeypatch.setattr(db_init, "create_database", lambda *a, **k: pytest.fail("reached the database"))
    config = {**config_manager.load_config(), "postgres_password": "wrong"}
    monkeypatch.setattr(db_init, "wait_until_accepting", lambda port, progress_cb: False)
    with pytest.raises(RuntimeError, match="PostgreSQL does not accept connections"):
        db_init.full_init(config)
    monkeypatch.setattr(db_init, "wait_until_accepting", lambda port, progress_cb: True)
    monkeypatch.setattr(db_init, "settle_password", lambda config, port: "PostgreSQL is running, but it refuses")
    with pytest.raises(RuntimeError, match="PostgreSQL is running, but it refuses"):
        db_init.full_init(config)


# -- what is laid is on the disk before a record says so (flush_tree) ------------------------

@pytest.fixture
def laid(tmp_path, monkeypatch):
    """Three files, and a disk that writes down which it was given; `does`
    says first what it makes of one."""
    for name in ("a.py", "b.py", "c.py"):
        (tmp_path / name).write_text(name)
    it = types.SimpleNamespace(root=tmp_path, given=[], does=lambda name, fd: None)

    def sync(fd):
        [name] = [p.name for p in tmp_path.iterdir() if os.path.samestat(p.stat(), os.fstat(fd))]
        it.does(name, fd)
        it.given.append(name)
    monkeypatch.setattr(config_manager, "sync_file", sync)
    return it


def test_a_disk_that_refuses_a_flush_is_an_error_once_the_others_are_down(laid):
    def refuses(name, fd):
        if name == "a.py":
            raise OSError(errno.EIO, "Input/output error")
    laid.does = refuses
    with pytest.raises(OSError, match="Input/output error") as refused:
        config_manager.flush_tree(laid.root)
    assert refused.value.filename.endswith("a.py") and sorted(laid.given) == ["b.py", "c.py"]


def test_a_file_another_program_holds_is_said_and_stops_no_installation(laid, monkeypatch, caplog):
    """A scanner on Windows."""
    def held(path, mode):
        if Path(path).name == "b.py":
            raise PermissionError(errno.EACCES, "The process cannot access the file", str(path))
        return open(path, mode)
    monkeypatch.setattr(config_manager, "open", held, raising=False)
    config_manager.flush_tree(laid.root)
    assert sorted(laid.given) == ["a.py", "c.py"] and "b.py was not flushed to the disk" in caplog.text


@posix
def test_windows_is_given_files_open_for_writing(laid, monkeypatch):
    """It flushes no other: the call fails on one open for reading."""
    import fcntl

    def commit(name, fd):
        if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
            raise OSError(errno.EBADF, "Bad file descriptor")
    laid.does = commit
    monkeypatch.setattr(config_manager, "os", types.SimpleNamespace(**{**vars(os), "name": "nt"}))
    config_manager.flush_tree(laid.root)
    assert sorted(laid.given) == ["a.py", "b.py", "c.py"]
    assert [(laid.root / name).read_text() for name in laid.given] == laid.given
