"""ServiceManager.close() is final (desktop/service_manager.py).

Quitting the launcher used to stop the services while a flow on another
thread — a scan's backend restart, settings being applied, a restore — could
still start them again, leaving a backend (or PostgreSQL) behind the closed
window. close() and every start share one lock: a start that is spawning
when close() comes is stopped by it, and no start begins afterwards. The
spawned "backend" is a real process; the steps before the spawn are stubbed."""

import subprocess
import sys
import threading
import types

import pytest

from desktop import backend_serve, config_manager, db_init, service_manager, utils
from desktop.service_manager import ServiceManager

REAL_POPEN = subprocess.Popen


@pytest.fixture
def sm(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "data"))
    for name in ("generate_env_file", "generate_mcp_config"):
        monkeypatch.setattr(config_manager, name, lambda *a, **k: None)
    monkeypatch.setattr(db_init, "ensure_media_tools", lambda *a, **k: {})
    monkeypatch.setattr(db_init, "media_tool_dirs", lambda *a, **k: [])
    monkeypatch.setattr(utils, "keep_awake", lambda enabled: None)
    monkeypatch.setattr(ServiceManager, "_ensure_backend_deps", lambda self, cb=None: None)
    monkeypatch.setattr(ServiceManager, "_free_port", lambda self, port: None)
    monkeypatch.setattr(ServiceManager, "_open_firewall", lambda *a, **k: None)
    monkeypatch.setattr(ServiceManager, "_get_backend_python", lambda self: sys.executable)
    monkeypatch.setattr(ServiceManager, "backend_env", lambda self, dirs=None: {})
    monkeypatch.setattr(backend_serve, "listen_for_ready",
                        lambda dsn: types.SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(ServiceManager, "_await_ready",
                        lambda self, proc, listener, token, progress_cb=None: None)
    monkeypatch.setattr(ServiceManager, "stop_postgres", lambda self: True)
    manager = ServiceManager({"ports": {"web": 18999, "postgres": 15999}})
    manager._backend_dir = tmp_path
    yield manager
    if manager.backend_proc and manager.backend_proc.poll() is None:
        manager.backend_proc.kill()


class SlowSpawn:
    """Popen that holds the spawn open until released, then starts a real
    long-lived stand-in for uvicorn."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.spawned = []

    def __call__(self, cmd, **kwargs):
        self.entered.set()
        assert self.release.wait(10)
        proc = REAL_POPEN([sys.executable, "-c", "import time; time.sleep(120)"])
        self.spawned.append(proc)
        return proc


def test_close_stops_a_start_caught_mid_spawn_and_refuses_the_next(sm, monkeypatch):
    spawn = SlowSpawn()
    monkeypatch.setattr(service_manager.subprocess, "Popen", spawn)
    result = {}
    starter = threading.Thread(target=lambda: result.setdefault("started", sm.start_backend()))
    starter.start()
    assert spawn.entered.wait(10)

    closer = threading.Thread(target=sm.close)
    closer.start()
    closer.join(0.5)
    assert closer.is_alive()            # waits for the spawn in flight

    spawn.release.set()
    starter.join(10)
    closer.join(20)
    assert not closer.is_alive()
    assert result["started"] is True
    assert spawn.spawned[0].wait(10) is not None   # close() stopped what that start spawned

    spawn.release.clear()
    assert sm.start_backend() is False
    assert len(spawn.spawned) == 1


def test_postgres_does_not_start_after_close(sm, monkeypatch):
    started = []
    monkeypatch.setattr(db_init, "ensure_postgres", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "get_pg_bin_dir", lambda *a, **k: "/nonexistent")
    monkeypatch.setattr(db_init, "initialize_cluster", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "cluster_made", lambda: True)
    monkeypatch.setattr(db_init, "start_postgres", lambda *a, **k: started.append(1) or True)

    sm.close()

    assert sm.start_postgres() is False
    assert started == []


def test_reopen_lets_starts_through_again(sm, monkeypatch):
    spawn = SlowSpawn()
    spawn.release.set()
    monkeypatch.setattr(service_manager.subprocess, "Popen", spawn)

    sm.close()
    assert sm.start_backend() is False
    sm.reopen()
    assert sm.start_backend() is True
    assert len(spawn.spawned) == 1


RULES = ["Sautium (TCP 18000)", "Sautium (TCP 8832,8833)", "Sautium (UDP 19002)", "Sautium (TCP 23456)"]


@pytest.fixture
def firewall(tmp_path, monkeypatch):
    """A Windows by its firewall alone: `there`, the rules it has; `prompts`,
    what an administrator was asked for; `answer`, ShellExecute's."""
    import ctypes
    fw = types.SimpleNamespace(there=set(), prompts=[], answer=5, admin=False)

    def run(argv, **kw):
        words = argv[3:]
        name = words[2].removeprefix("name=")
        if words[0] == "show":
            listed = sorted(fw.there) if name == "all" else [name] * (name in fw.there)
            return types.SimpleNamespace(returncode=0 if listed else 1, stdout="\n".join(listed))
        if fw.admin:
            (fw.there.add if words[0] == "add" else fw.there.discard)(name)
        return types.SimpleNamespace(returncode=0 if fw.admin else 1, stdout="")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    config_manager.get_data_dir().mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(service_manager.sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(service_manager.subprocess, "run", run)
    monkeypatch.setattr(ServiceManager, "_get_backend_python", lambda self: "python.exe")
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(shell32=types.SimpleNamespace(
        ShellExecuteW=lambda owner, verb, program, words, *a: fw.prompts.append((verb, program, words)) or fw.answer)),
        raising=False)
    fw.node = lambda web=18000: ServiceManager({"ports": {"web": web}, "p2p": {"listen_port": 23456}})
    return fw


def test_every_rule_is_asked_for_in_one_prompt_said_before_it_comes(firewall):
    """Up to four prompts of "Network Command Shell", with no word before
    them (until 2026-12-23)."""
    firewall.answer, firewall.there, said = 42, {"Sautium (TCP 21111)", "Other (TCP 22222)"}, []
    firewall.node()._open_firewall(lambda text: said.append((text, len(firewall.prompts))))
    assert said == [(service_manager.FIREWALL_ASKED, 0)]
    [(verb, program, words)] = firewall.prompts
    assert (verb, program) == ("runas", "cmd") and words[:4] == '/c "' and words[-1] == '"'
    commands = words[4:-1].split(" & ")
    assert [c.split('"')[1].removeprefix("name=") for c in commands] == RULES + ["Sautium (TCP 21111)"]
    assert commands[1] == ('netsh advfirewall firewall add rule "name=Sautium (TCP 8832,8833)" dir=in action=allow '
                           "protocol=TCP localport=8832,8833 profile=any")
    assert commands[-1] == 'netsh advfirewall firewall delete rule "name=Sautium (TCP 21111)"'
    firewall.there = set(RULES)
    firewall.node()._open_firewall(said.append)
    assert len(firewall.prompts) == len(said) == 1


def test_an_administrator_is_asked_for_nothing(firewall):
    firewall.admin, firewall.there = True, {"Sautium (TCP 21111)"}
    firewall.node()._open_firewall()
    assert firewall.there == set(RULES) and firewall.prompts == []


def test_a_declined_firewall_prompt_is_an_answer(firewall):
    """Asked again at every start (until 2026-12-23)."""
    first = firewall.node()
    first._open_firewall()
    [note] = first.take_start_notes()
    assert "Sautium will not ask again" in note and note.endswith("and add python.exe")
    second = firewall.node()
    second._open_firewall()
    assert len(firewall.prompts) == 1 and second.take_start_notes() == []
    moved = firewall.node(web=18001)            # another port is another question, and the only one
    moved._open_firewall()
    assert len(firewall.prompts) == 2 and firewall.prompts[1][2].count("add rule") == 1
    assert "18001" in firewall.prompts[1][2]


def test_a_prompt_that_could_not_be_shown_is_no_answer(firewall):
    firewall.answer = 2
    for _ in range(2):
        node = firewall.node()
        node._open_firewall()
        assert node.take_start_notes() == []
    assert len(firewall.prompts) == 2
