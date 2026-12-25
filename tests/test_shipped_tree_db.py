"""The tree as an installer ships it, started by the launcher's own code under
a home nobody here has: a name with a space, a Cyrillic letter and an
apostrophe, a proxy the person set for their work, the switches they set for
their own programs. What a checkout on a maintainer's machine never met
(INSTALL-2): the payload's folders alone, no `docs`, no `tests`, no `.git`,
under `~/.local/share/Sautium`.

One node, started once: its backend answers, the commands the docs name are
typed in its folder with nothing of the launcher's in the environment, a scan
brings in a file whose path carries the same letters, and the assistant's
tools reach the node as an agent starts them. Of the launcher's start only two
things are stood in for: the package install (there is no lock for Linux) and
the cluster, which is the suite's own."""

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import venv

import mutagen
import numpy
import psycopg2
import pytest
import soundfile

from desktop.build_common import PAYLOAD_ROOTS
from tests.conftest import REPO_ROOT

HOME = "Олег О'Браєн Jr"
# What a person's own shell may hold: each of these once reached the node
THEIRS = {"DEBUG": "*", **{name: "http://127.0.0.1:9" for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")}}

_START = """
import os, sys
from desktop import config_manager as cm, python_env, service_manager
from urllib.parse import urlparse
dsn = urlparse(os.environ.pop("SUITE_DSN"))
web, media, gena = map(int, os.environ.pop("SUITE_PORTS").split())
config = cm.load_config()
config.update(first_run_complete=True, music_path=os.environ.pop("SUITE_MUSIC"), birth_preset="models_off")
config["ports"].update(web=web, media=media, gena=gena)
cm.save_config(config)
write = cm.generate_env_file

def of_the_suites_cluster(config, path):
    write(config, path)
    with open(path, "a", encoding="utf-8") as out:
        out.write(f"POSTGRES_HOST={dsn.hostname}\\nPOSTGRES_PORT={dsn.port}\\nPOSTGRES_USER={dsn.username}\\n"
                  f"POSTGRES_PASSWORD={dsn.password}\\nPOSTGRES_DB={dsn.path[1:]}\\n")
cm.generate_env_file = of_the_suites_cluster
cm.local_db_dsn = lambda config: dsn.geturl()
service_manager.ServiceManager._ensure_backend_deps = lambda self, progress=None: python_env.ensure_project_pth()
manager = service_manager.ServiceManager(config)
print("started:", manager._start_backend(lambda line: None), flush=True)
sys.stdin.read()
manager.stop_backend()
"""

# This machine is no container for the node: none left its marker, and the node
# does not take a Linux for a Docker one's, as it takes every other (main's
# start, which writes to /app/data there). The rest reads "linux…" as ever.
_NO_CONTAINER = """
import os, sys, sysconfig
sysconfig.get_config_vars()
_stat = os.stat
def stat(path, *args, **how):
    if not isinstance(path, int) and os.fspath(path) in ("/.dockerenv", "/run/.containerenv"):
        raise FileNotFoundError(2, "No such file or directory", str(path))
    return _stat(path, *args, **how)
os.stat = stat
sys.platform = "linux-launcher"
"""


def _free_ports(n: int) -> list:
    held = [socket.create_server(("127.0.0.1", 0)) for _ in range(n)]
    ports = [s.getsockname()[1] for s in held]
    for s in held:
        s.close()
    return ports


@pytest.fixture(scope="module")
def node(scratch_dsn, tmp_path_factory):
    home = tmp_path_factory.mktemp("home") / HOME
    data = home / ".local" / "share" / "Sautium"
    for root in PAYLOAD_ROOTS:
        shutil.copytree(REPO_ROOT / root, data / "app" / root,
                        ignore=shutil.ignore_patterns("__pycache__", "data", ".env", "mcp-*.json"))
    shutil.copy2(REPO_ROOT / "desktop" / "build_common.py", data / "app" / "desktop")
    (data / "app" / ".sautium_build").write_text("0.0.0+a-test\n")
    # A Mac's shape: the runtime beside the tree, this install's alone
    venv.create(data / "runtime", system_site_packages=True, symlinks=True)
    python = data / "runtime" / "bin" / "python3"
    [site] = (data / "runtime" / "lib").glob("python*/site-packages")
    (site / "sitecustomize.py").write_text(_NO_CONTAINER)
    song = home / "Музика" / "Rock'n'Roll – Ґанок" / "01 – Ніч, яка місячна.flac"
    song.parent.mkdir(parents=True)
    soundfile.write(song, numpy.zeros((44100, 2)), 44100, subtype="PCM_16")
    tags = mutagen.File(song)
    tags.update(title="Ніч, яка місячна", artist="Хтось", album="Rock'n'Roll – Ґанок", tracknumber="1")
    tags.save()
    env = {**{k: os.environ[k] for k in ("PATH", "LANG", "LD_LIBRARY_PATH") if k in os.environ},
           **THEIRS, "HOME": str(home)}
    ports = _free_ports(3)
    launcher = subprocess.Popen(
        [python, "-c", _START], cwd=data / "app", stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env={**env, "SUITE_DSN": scratch_dsn, "SUITE_MUSIC": str(home / "Музика"), "SUITE_PORTS": " ".join(map(str, ports))})
    try:
        said = launcher.stdout.readline().strip()
        log = data / "backend.log"
        assert said == "started: None", f"{said}\n{log.read_text(encoding='utf-8')[-3000:] if log.exists() else ''}"
        yield type("Node", (), {"home": home, "data": data, "python": python, "env": env, "web": ports[0],
                                "song": song, "log": log})
    finally:
        launcher.stdin.close()
        launcher.wait(60)


def _typed(node, *argv: str) -> str:
    run = subprocess.run([node.python, "-m", *argv], cwd=node.data / "app" / "backend", env=node.env,
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout


def test_the_shipped_tree_runs_in_a_home_of_any_name(node, scratch_dsn):
    said = _typed(node, "cli", "scan")
    with psycopg2.connect(scratch_dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT file_path FROM media_files")
        assert cur.fetchall() == [(str(node.song),)], said
    assert re.search(r"^.*[Tt]racks.*\b1\b", _typed(node, "cli", "stats"), re.M)
    assert "owned: 1" in _typed(node, "backup", "export", "--plan")
    assert f":{node.web}/#pair=" in _typed(node, "pairing")

    # The assistant's tools, as an agent starts them: from the file the
    # launcher wrote, with that file's environment and nothing of the node's
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    server = json.loads((node.data / "app" / "backend" / "mcp-windows.json").read_text("utf-8"))["mcpServers"]["assistant"]

    async def asked():
        async with stdio_client(StdioServerParameters(command=server["command"], args=server["args"],
                                                      env={**node.env, **server["env"]})) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await session.call_tool("get_player_state", {})
    state = asyncio.run(asked())
    assert "output" in json.loads(state.content[0].text), state.content[0].text
