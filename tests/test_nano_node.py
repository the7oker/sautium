"""The smallest node, "Nano" (PI-NODE-2B): no model runs, the streaming
library is off, it relays for nobody — three owner's switches a small board
is born with. Since 2026-11-22 it passes on what it holds, like every node
(PI-NODE-2C §11): "pass on what this node holds" is the owner's switch, no
longer a small board's birth.

- The birth preset (db_migrate): written once, before the seed step, only
  where the owner's row does not exist; a node born Nano downloads no seed.
- The model switch (hardware_profile): off, the process never imports torch
  — checked in a process of its own, through the node's first start and its
  stop (main.lifespan), the profile and a Sound query; with the model stack
  absent, as an m0 image has it, the same start comes up and asks for none of
  it (B-414); the route that moves it.
- What a node with no model says instead of failing or waiting for ever:
  Discovery's `unavailable`, the assistant's three model-backed tools, the
  analysis routes, the radio, the Library's answer the line under its
  analysis rows reads (`local_analysis`).
- Streaming follows the streaming library's switch, both ways, while the
  process runs.
- Taking without passing on: the two sides of the sharing switch.
- The image's health check is not logged; a Raspberry Pi's weak supply is
  said once.
On a real PostgreSQL where a test reads or writes rows; skipped without one.
"""

import json
import logging
import os
import re
import subprocess
import sys
import types
from pathlib import Path
from urllib.parse import urlparse

import pytest

# These tests move the owner's models switch and read it back from their database
pytestmark = pytest.mark.models_switch

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
import psycopg2.pool  # noqa: E402

import hardware_profile  # noqa: E402


@pytest.fixture
def db(scratch_dsn, monkeypatch):
    """The scratch database behind db_pool and config.settings, its settings
    emptied; yields an autocommit cursor."""
    import db_pool
    from config import settings
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                           postgres_user=url.username, postgres_password=url.password,
                           postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    pool = psycopg2.pool.ThreadedConnectionPool(1, 3, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    # The sessions too: database's engine is bound when the module is first
    # imported — to this scratch database only where this file's test is the
    # process's first to import it
    import database
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(autocommit=False, autoflush=False, bind=engine))
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("DELETE FROM user_settings")
        c.execute("DELETE FROM _schema_migrations WHERE filename = 'birth_preset_v1'")
        yield c
    conn.close()
    pool.closeall()
    engine.dispose()


def _settings(c) -> dict:
    c.execute("SELECT key, value FROM user_settings")
    return dict(c.fetchall())


def _profile(models: str, name: str = "lite"):
    return hardware_profile.HardwareProfile(
        name=name, source="auto", device="cpu", accel_name=None, accel_memory_gb=4.0,
        ram_gb=4.0, cores=4, models=models)


# -- the birth preset ------------------------------------------------------------------

def _other_steps_done(monkeypatch, db_migrate):
    marked = db_migrate._marked
    monkeypatch.setattr(db_migrate, "_marked", lambda c, name: (
        marked(c, name) if name == "birth_preset_v1" else not name.startswith("seed_v")))


def test_a_node_born_nano_gets_its_switches_before_the_seed_and_downloads_none(db, monkeypatch):
    db_migrate = pytest.importorskip("db_migrate")
    import seed_import
    _other_steps_done(monkeypatch, db_migrate)
    monkeypatch.setenv("SAUTIUM_BIRTH_PRESET", "nano")
    monkeypatch.setattr(seed_import, "bundle_info", lambda: {
        "version": 0, "url": "https://seed.invalid/bundle", "sha256": "0" * 64, "size": 1})

    def no_download(*a, **kw):
        raise AssertionError("a node born with its streaming library off fetched the seed")
    monkeypatch.setattr(seed_import.urllib.request, "urlopen", no_download)
    monkeypatch.setattr(seed_import, "bundle_path", lambda info: Path("/nonexistent/bundle"))

    out = db_migrate.apply_pending()
    assert out["birth_preset"] == {"preset": "nano", "written": [
        "compute.models", "discovery.phantom_layer", "p2p.relay_enabled"]}
    assert out["seed"] == {"complete": False, "skipped": "phantom_layer_off"}
    # No row for "pass on": the default (on) holds, and the owner's switch writes the first one
    assert _settings(db) == {"compute.models": False, "discovery.phantom_layer": False,
                             "p2p.relay_enabled": False, "node.birth_preset": "nano"}
    sync_router = pytest.importorskip("routers.sync")
    sync_router.sharing_changed()
    assert (sync_router.sharing_enabled(), sync_router.serving_enabled()) == (True, True)
    assert hardware_profile.models_switch() is False

    # The owner turns the models on; no later start writes the preset again
    db.execute("UPDATE user_settings SET value = 'true' WHERE key = 'compute.models'")
    assert "birth_preset" not in db_migrate.apply_pending()
    assert _settings(db)["compute.models"] is True


def test_the_preset_keeps_a_row_the_owner_already_has(db, scratch_dsn, monkeypatch):
    db_migrate = pytest.importorskip("db_migrate")
    db.execute("INSERT INTO user_settings (key, value) VALUES ('discovery.phantom_layer', 'true')")
    monkeypatch.setenv("SAUTIUM_BIRTH_PRESET", "nano")
    conn = psycopg2.connect(scratch_dsn)
    try:
        assert db_migrate._apply_birth_preset(conn) == {
            "preset": "nano", "written": ["compute.models", "p2p.relay_enabled"]}
    finally:
        conn.close()
    assert _settings(db)["discovery.phantom_layer"] is True


def test_a_node_that_already_lives_is_not_born_again(db, monkeypatch):
    """The first pass under this code marks a database with no preset; the
    variable set in .env afterwards changes nothing."""
    db_migrate = pytest.importorskip("db_migrate")
    import seed_import
    _other_steps_done(monkeypatch, db_migrate)
    monkeypatch.setattr(seed_import, "bundle_info", lambda: None)
    monkeypatch.delenv("SAUTIUM_BIRTH_PRESET", raising=False)
    assert db_migrate.apply_pending()["birth_preset"] == {"preset": None, "written": []}
    monkeypatch.setenv("SAUTIUM_BIRTH_PRESET", "nano")
    assert "birth_preset" not in db_migrate.apply_pending()
    assert _settings(db) == {}


def test_a_name_that_is_no_preset_stops_the_start_and_marks_nothing(db, monkeypatch):
    db_migrate = pytest.importorskip("db_migrate")
    import seed_import
    _other_steps_done(monkeypatch, db_migrate)
    monkeypatch.setattr(seed_import, "bundle_info", lambda: None)
    monkeypatch.setenv("SAUTIUM_BIRTH_PRESET", "tiny")
    with pytest.raises(ValueError, match="names no preset"):
        db_migrate.apply_pending()
    db.execute("SELECT 1 FROM _schema_migrations WHERE filename = 'birth_preset_v1'")
    assert db.fetchone() is None


# -- the model switch --------------------------------------------------------------------

def test_the_switch_is_on_while_never_set_and_off_only_by_the_owners_false(db):
    assert hardware_profile.models_switch() is True
    db.execute("INSERT INTO user_settings (key, value) VALUES ('compute.models', 'false')")
    assert hardware_profile.models_switch() is False
    db.execute("UPDATE user_settings SET value = 'true'")
    assert hardware_profile.models_switch() is True


def test_models_off_or_absent_is_decided_before_torch_is_imported(monkeypatch):
    """`None` in sys.modules makes any `import torch` fail: the off and
    absent answers come without one."""
    monkeypatch.setitem(sys.modules, "torch", None)
    monkeypatch.setattr(hardware_profile.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(hardware_profile, "models_switch", lambda: False)
    assert hardware_profile._detect_hardware()[0::5] == ("cpu", "off")
    monkeypatch.setattr(hardware_profile.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(hardware_profile, "models_switch", lambda: pytest.fail("asked of no stack"))
    assert hardware_profile._detect_hardware()[0::5] == ("cpu", "absent")


def test_a_node_with_no_model_is_lite_and_named_nano():
    for models in ("off", "absent"):
        profile = _profile(models)
        assert profile.nano and not profile.ml_available and not profile.local_analysis
        assert profile.prewarm_keys == () and not profile.instruments_by_default
        assert not profile.translation_available
        assert profile.describe()["models"] == models and profile.describe()["nano"] is True
    assert not _profile("on").nano
    # A forced tier a machine cannot honour is still no Nano, and runs no model
    forced = _profile("off", name="full")
    assert not forced.nano and forced.prewarm_keys == ()


# What an m0 image leaves out: the model stack (requirements-ml.txt, by the
# names its lines import as), and the hub client all of it brings
MODEL_STACK = sorted({re.match(r"[\w.-]+", line).group(0).lower().replace("-", "_")
                      for line in (BACKEND / "requirements-ml.txt").read_text().splitlines()
                      if line.strip() and not line.startswith("#")} | {"huggingface_hub"})

# The node's first start and its stop as uvicorn runs them (main.lifespan),
# a Sound query between. Nothing of the machine it runs on is reached: the
# peer surface, the network and the streaming preview off (no port is bound),
# no HQPlayer driven, no master's start, no agent fetched into a cache of the
# node's. "absent": the stack is not there, as on an m0 image — the path
# finder finds none of it, so find_spec answers None and an import fails with
# "No module named" — and every import of it is written down, one a start
# step catches and logs included: at the import machinery's load of a module
# not loaded yet (_find_and_load), which the import statement and
# import_module both pass through and a find_spec probe does not. Never an
# audit hook: a Python one runs on every event, sys.settrace's among them,
# and reopens the window in which a thread starting under coverage dies
# (LAB-FLAKES-3 § 2.3, B-526). Not `None` in sys.modules: libraries the
# image has (scipy's array API) take a "torch" key there for torch itself.
_NO_MODEL_PROBE = r"""
import asyncio, importlib._bootstrap, importlib.machinery, json, sys, traceback
models, stack, role, mcp = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3], sys.argv[4]
asked = []
if models == "absent":
    assert not set(stack) & set(sys.modules), sorted(set(stack) & set(sys.modules))
    class _Absent(importlib.machinery.PathFinder):
        @classmethod
        def find_spec(cls, name, path=None, target=None):
            if name.partition(".")[0] in stack:
                return None
            return super().find_spec(name, path, target)
    sys.meta_path[:] = [_Absent if f is importlib.machinery.PathFinder else f for f in sys.meta_path]
    _find_and_load = importlib._bootstrap._find_and_load
    def _asked(name, import_):
        if name.partition(".")[0] in stack:
            asked.append(f"{name}:\n" + "".join(traceback.format_stack(limit=10)))
        return _find_and_load(name, import_)
    importlib._bootstrap._find_and_load = _asked
from desktop import db_init
db_init.ASSISTANT_ROLE = role                 # the run's own login (conftest)
import logging.config
from config import LOGGING_CONFIG
logging.config.dictConfig(LOGGING_CONFIG)     # as a start does (entrypoint.py, backend_serve)
import claude_code_runner
claude_code_runner.MCP_CONFIG_PATH = mcp      # never a node's own file
import main                                   # every router, as the node imports them
import hardware_profile

async def start():
    async with main.lifespan(main.app):
        profile = hardware_profile.resolve()
        assert profile.models == models and profile.nano, profile
        from routers.discovery import run_search
        answer = await asyncio.to_thread(run_search, "track", sound="calm piano at night")
        assert answer["unavailable"] and not answer["warming"] and answer["results"] == [], answer
        assert hardware_profile.cap_torch_threads() is None
        print("STARTED", flush=True)

asyncio.run(start())
print("LOADED", sorted(m for m in stack if sys.modules.get(m) is not None))
print("ASKED", len(asked))
print("\n".join(asked))
"""


@pytest.mark.parametrize("models", ["off", "absent"])
def test_a_node_with_no_model_starts_and_stops_without_the_model_stack(models, tmp_path):
    """A node born Nano, its first start: with the stack installed and the
    switch off (an m1 image, a launcher) it imports none of it; with the stack
    absent (an m0 image) it comes up all the same and never asks for it. A
    start step that reached torch on such a node (B-414: artist_kin's start
    imported device, which imported torch) fails here."""
    if models == "off":
        pytest.importorskip("torch")          # where the stack is absent there is nothing to hold
    from tests.conftest import ASSISTANT_ROLE, PG, _recreate
    name = f"sautium_test_nano_start_{models}"
    if not _recreate(name, create=True):
        pytest.skip("no PostgreSQL for a scratch database")
    (tmp_path / "identity").mkdir()
    (tmp_path / "music").mkdir()
    env = dict(os.environ, POSTGRES_HOST=PG["host"], POSTGRES_PORT=str(PG["port"]),
               POSTGRES_USER=PG["user"], POSTGRES_PASSWORD=PG["password"], POSTGRES_DB=name,
               PYTHONPATH=os.pathsep.join([str(BACKEND), str(REPO)]), SAUTIUM_BIRTH_PRESET="nano",
               P2P_ENABLED="false", P2P_SYNC_PORT="0", P2P_IDENTITY_DIR=str(tmp_path / "identity"),
               MUSIC_LIBRARY_PATH=str(tmp_path / "music"), STREAMING_PREVIEW_ENABLED="false",
               HQPLAYER_ENABLED="false", SAUTIUM_MASTER="0", XDG_CACHE_HOME=str(tmp_path / "cache"))
    for variable in ("SAUTIUM_PROFILE", "HQPLAYER_HOST", "DEFAULT_PROVIDER", "SAUTIUM_CLAUDE_CODE",
                     "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_COMPAT_API_KEY"):
        env.pop(variable, None)
    try:
        out = subprocess.run([sys.executable, "-c", _NO_MODEL_PROBE, models, json.dumps(MODEL_STACK),
                              ASSISTANT_ROLE, str(tmp_path / "mcp.json")],
                             capture_output=True, text=True, env=env, cwd=BACKEND, timeout=300)
    finally:
        _recreate(name, create=False)
    said = out.stdout + out.stderr
    assert out.returncode == 0 and "STARTED" in out.stdout, said[-4000:]
    assert "LOADED []" in out.stdout and "ASKED 0" in out.stdout, said[-4000:]
    # an import of the stack a start step caught and logged
    assert not re.search(r"No module named '(%s)\b" % "|".join(MODEL_STACK), said), said[-4000:]


# The live transition a launcher makes once its stack lands (FIRST-RUN-1,
# backend/ml_stack.attach): the node starts with the stack absent, as above;
# then the path finder finds it again — the folder "arrives" — and the
# attach makes every start-up decision again in the running process. The
# pre-warm, the streaming enrichers and the background loop's counts are
# written down rather than run.
_ATTACH_PROBE = r"""
import asyncio, importlib.machinery, json, sys
stack, role, mcp, folder = json.loads(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
class _Absent(importlib.machinery.PathFinder):
    # The stack is found in its folder alone, and only once that folder is
    # on the path: absent at the start, the folder's own when attached
    @classmethod
    def find_spec(cls, name, path=None, target=None):
        if name.partition(".")[0] in stack and path is None:
            return super().find_spec(name, [p for p in sys.path if p == folder], target)
        return super().find_spec(name, path, target)
sys.meta_path[:] = [_Absent if f is importlib.machinery.PathFinder else f for f in sys.meta_path]
from desktop import db_init
db_init.ASSISTANT_ROLE = role
import logging.config
from config import LOGGING_CONFIG
logging.config.dictConfig(LOGGING_CONFIG)
import claude_code_runner
claude_code_runner.MCP_CONFIG_PATH = mcp
import main, hardware_profile, model_cache, ml_stack
import background_enrichment
from streaming import service as streaming_service
from desktop.p2p import load_meter
from routers import settings as settings_router
said = {"prewarm": [], "enrichers": 0, "arrived": 0, "capped": []}
model_cache.prewarm = lambda keys, stop=None: said["prewarm"].append(list(keys))
streaming_service.restart_enrichers = lambda settings: said.__setitem__("enrichers", said["enrichers"] + 1)
background_enrichment.models_arrived = lambda: said.__setitem__("arrived", said["arrived"] + 1)
real_cap = hardware_profile.cap_torch_threads
hardware_profile.cap_torch_threads = lambda profile=None: said["capped"].append(profile.name) or real_cap(profile)

async def start():
    async with main.lifespan(main.app):
        assert hardware_profile.resolve().models == "absent"
        assert "torch" not in sys.modules
        meter = load_meter.current()
        said["capped"].clear()                    # the start's own, of the Nano profile
        import pathlib
        await asyncio.to_thread(ml_stack._take, pathlib.Path(folder))
        await asyncio.to_thread(ml_stack.join)    # the pre-warm, on a thread of its own
        import torch
        from transformers.utils import is_torch_available
        profile = hardware_profile.resolve()
        state = settings_router.get_hardware_profile()
        out = {"models": profile.models, "name": profile.name, "path": folder in sys.path,
               "torch_from": torch.__file__.startswith(folder),
               "phase": ml_stack._state.get("phase"), "attached": ml_stack._state.get("attached"),
               "kept": model_cache.kept(), "models_kept": settings_router.models_kept(),
               "prewarm_keys": list(profile.prewarm_keys), "said": said,
               "meter": meter is None or meter.profile == profile.name,
               "torch_seen": is_torch_available(), "state_models": state["models"],
               "nano": state["nano"]}
        try:
            ml_stack.attach(pathlib.Path(folder + "-another"))
            out["second"] = "attached"
        except RuntimeError as e:
            out["second"] = str(e)
        print("ATTACHED " + json.dumps(out), flush=True)

asyncio.run(start())
"""


def _stack_folder(folder: Path) -> None:
    """The model stack as a folder of its own, as stage 2 lays it: here its
    top-level packages linked from this interpreter's site-packages."""
    import importlib.util
    for name in MODEL_STACK:
        spec = importlib.util.find_spec(name)
        if spec is None or spec.origin is None:
            continue
        source = Path(spec.origin).parent if spec.submodule_search_locations else Path(spec.origin)
        (folder / source.name).symlink_to(source, target_is_directory=source.is_dir())


def test_a_node_born_without_its_stack_takes_it_live_when_it_lands(tmp_path):
    """A launcher's first start is Nano by absence; the stack's folder
    arriving is taken by the running process (no restart): torch imported
    from the folder appended to its path, the profile the machine's, the
    torch threads capped, the load meter re-tiered, the models kept as the
    owner's setting says and their pre-warm run after it, streaming's
    enrichers and the background loop's counts told, transformers sees
    torch, and the stage says it is done. A second attach refuses: the
    stack is in."""
    pytest.importorskip("torch")
    from tests.conftest import ASSISTANT_ROLE, PG, _recreate
    name = "sautium_test_nano_attach"
    if not _recreate(name, create=True):
        pytest.skip("no PostgreSQL for a scratch database")
    (tmp_path / "identity").mkdir()
    (tmp_path / "music").mkdir()
    (tmp_path / "stack").mkdir()
    _stack_folder(tmp_path / "stack")
    env = dict(os.environ, POSTGRES_HOST=PG["host"], POSTGRES_PORT=str(PG["port"]),
               POSTGRES_USER=PG["user"], POSTGRES_PASSWORD=PG["password"], POSTGRES_DB=name,
               PYTHONPATH=os.pathsep.join([str(BACKEND), str(REPO)]),
               P2P_ENABLED="false", P2P_SYNC_PORT="0", P2P_IDENTITY_DIR=str(tmp_path / "identity"),
               MUSIC_LIBRARY_PATH=str(tmp_path / "music"), STREAMING_PREVIEW_ENABLED="false",
               HQPLAYER_ENABLED="false", SAUTIUM_MASTER="0", XDG_CACHE_HOME=str(tmp_path / "cache"))
    # a launcher's first start: no preset, the owner's switch never set (on)
    for variable in ("SAUTIUM_BIRTH_PRESET", "SAUTIUM_PROFILE", "HQPLAYER_HOST", "DEFAULT_PROVIDER", "SAUTIUM_CLAUDE_CODE",
                     "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_COMPAT_API_KEY"):
        env.pop(variable, None)
    try:
        out = subprocess.run([sys.executable, "-c", _ATTACH_PROBE, json.dumps(MODEL_STACK), ASSISTANT_ROLE,
                              str(tmp_path / "mcp.json"), str(tmp_path / "stack")],
                             capture_output=True, text=True, env=env, cwd=BACKEND, timeout=600)
    finally:
        _recreate(name, create=False)
    said = out.stdout + out.stderr
    assert out.returncode == 0 and "ATTACHED " in out.stdout, said[-4000:]
    got = json.loads(out.stdout.split("ATTACHED ", 1)[1].splitlines()[0])
    assert got["models"] == "on" and got["state_models"] == "on" and got["path"], got
    assert got["torch_from"] and (got["phase"], got["attached"]) == ("done", True), got
    assert got["torch_seen"] and got["meter"] and got["said"]["capped"] == [got["name"]], got
    assert got["kept"] == got["models_kept"], got
    assert got["said"]["prewarm"] == ([got["prewarm_keys"]] if got["kept"] and got["prewarm_keys"] else []), got
    assert got["said"]["enrichers"] == 1 and got["said"]["arrived"] == 1, got
    assert "already in this process" in got["second"], got


def test_a_launchers_stack_ready_and_not_taken_says_it_is_on_from_the_next_start(db, monkeypatch):
    """What an old copy left in site-packages keeps the built stack out of
    this session (ml_stack.foreign): the row says the words a switch that a
    start applies says."""
    settings_router = pytest.importorskip("routers.settings")
    import ml_stack
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("absent"))
    monkeypatch.setattr(ml_stack, "applies", lambda: True)
    stage = {"phase": "done", "attached": False, "download_bytes": 8 * 1024 ** 3, "tier": "full"}
    monkeypatch.setattr(ml_stack, "state", lambda: dict(stage))
    state = settings_router.get_hardware_profile()
    assert (state["models"], state["models_switch"], state["restart_required"]) == ("absent", True, True)
    stage["phase"] = "downloading"
    assert settings_router.get_hardware_profile()["restart_required"] is False


def test_the_switchs_route_stores_it_and_says_a_restart_applies_it(db, monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    from fastapi import HTTPException
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("on", name="standard"))
    state = settings_router.put_models_switch(settings_router.ModelsPrefs(on=False))
    assert _settings(db) == {"compute.models": False}
    assert (state["models"], state["models_switch"], state["restart_required"]) == ("on", False, True)
    # After the restart the profile and the switch agree
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("off"))
    state = settings_router.get_hardware_profile()
    assert (state["models"], state["nano"], state["restart_required"]) == ("off", True, False)
    assert settings_router.put_models_switch(settings_router.ModelsPrefs(on=True))["restart_required"]
    # An install set up without the models has no switch to move
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("absent"))
    with pytest.raises(HTTPException) as refused:
        settings_router.put_models_switch(settings_router.ModelsPrefs(on=True))
    assert refused.value.status_code == 409 and "set up without" in refused.value.detail
    assert not settings_router.get_hardware_profile()["restart_required"]


# -- what a node with no model says --------------------------------------------------------

@pytest.mark.parametrize("params", [{"sound": "calm piano"}, {"lyrics": "rain and sadness"},
                                    {"q": "a British rock band", "scope": "bio"}])
def test_a_model_backed_scope_is_unavailable_not_warming_where_no_model_runs(db, monkeypatch, params):
    discovery = pytest.importorskip("routers.discovery")
    import discovery_engine
    kicked = []
    monkeypatch.setattr(discovery_engine, "_kick_model", kicked.append)      # no model is loaded here
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("off"))
    target = "artist" if params.get("scope") == "bio" else "track"
    answer = discovery.run_search(target, **params)
    assert (answer["unavailable"], answer["warming"], answer["limited"]) == (True, False, False)
    # ...and where one does, a cold model is "warming" as before
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("on"))
    answer = discovery.run_search(target, **params)
    assert (answer["unavailable"], answer["warming"]) == (False, True)


def test_the_names_scope_needs_no_model_anywhere(db, monkeypatch):
    discovery = pytest.importorskip("routers.discovery")
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("absent"))
    answer = discovery.run_search("track", q="hello")
    assert (answer["unavailable"], answer["warming"]) == (False, False)


def test_the_assistants_model_backed_tools_say_why(monkeypatch):
    """Both tool surfaces word the engine's state through one function; a
    bare "(0 results)" told an agent nothing it could pass on."""
    import assistant_queries as aq
    assert aq.search_note({"results": []}) == ""
    assert "none runs on this node" in aq.search_note({"unavailable": True})
    assert "still loading" in aq.search_note({"warming": True})
    assert aq.with_note("x", "") == "x" and aq.with_note("x", "why") == "x\n\nwhy"

    definitions = pytest.importorskip("tools.definitions")
    from routers import discovery
    monkeypatch.setattr(discovery, "run_search", lambda target, **params: {
        "results": [], "unavailable": True, "warming": False, "limited": False})
    for text in (definitions._h_search_semantic("calm piano"),
                 definitions._h_search_lyrics("rain"),
                 definitions._h_search_artists("a rock band", by_bio=True)):
        assert "none runs on this node" in text, text

    source = (REPO / "mcp" / "assistant_server.py").read_text(encoding="utf-8")
    # its definition, the plain reader over it, and the three tools
    assert source.count("_discovery_noted(") == 5
    assert "aq.search_note(data)" in source


def test_the_analysis_routes_refuse_where_no_model_runs(monkeypatch):
    monkeypatch.chdir(BACKEND)                 # main mounts static/ relative to its directory
    main = pytest.importorskip("main")
    import asyncio
    from fastapi import HTTPException
    for models, words in (("off", "switched off"), ("absent", "no AI models installed")):
        monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile(models))
        with pytest.raises(HTTPException) as refused:
            asyncio.run(main.enrich_start())
        assert refused.value.status_code == 400 and words in refused.value.detail
        with pytest.raises(HTTPException) as refused:
            main._require_models()
        assert "arrives from other Sautium nodes" in refused.value.detail
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("on"))
    main._require_models()


@pytest.mark.parametrize("stack, forced, nano", [
    ("installed", None, True),       # a small board: lite on its CPU, the owner's switch off
    ("installed", "full", False),    # the switch off on a tier forced the machine cannot honour
    ("absent", None, True),          # an m0 image: no model stack at all
])
def test_the_librarys_answer_says_a_node_with_no_model_analyses_nothing(db, monkeypatch, stack, forced, nano):
    """The Library's line under its analysis rows promises an analysis on this
    machine by the answer's `local_analysis` (B-488; main.analysis_flags, the
    answer's one source of it — tests/test_library_counts_db.py holds the
    answer to it), the flag the analysis run's skip_sonic reads: false on
    Nano and wherever the owner switched the AI models off, read here through
    the switch's own row and the profile's own resolution."""
    monkeypatch.chdir(BACKEND)                 # main mounts static/ relative to its directory
    main = pytest.importorskip("main")         # imported before find_spec answers for torch
    db.execute("INSERT INTO user_settings (key, value) VALUES ('compute.models', 'false')")
    find_spec = hardware_profile.importlib.util.find_spec
    monkeypatch.setattr(hardware_profile.importlib.util, "find_spec", lambda name, *rest: (
        (object() if stack == "installed" else None) if name == "torch" else find_spec(name, *rest)))
    if forced:
        monkeypatch.setenv("SAUTIUM_PROFILE", forced)
    else:
        monkeypatch.delenv("SAUTIUM_PROFILE", raising=False)
    # a resolution of this test's own: the process's cached profile stays as it was
    monkeypatch.setattr(hardware_profile, "resolve",
                        hardware_profile.functools.lru_cache(maxsize=1)(hardware_profile.resolve.__wrapped__))
    profile = hardware_profile.resolve()
    assert profile.models == ("off" if stack == "installed" else "absent") and profile.nano is nano
    assert main.analysis_flags() == {"local_analysis": False, "analysis_available": False}


@pytest.mark.parametrize("name", ["lite", "full"])
def test_the_librarys_answer_says_a_node_with_its_models_analyses(monkeypatch, name):
    """A Pi's lite analyses as a card's full does: the line says the tracks
    will be analysed again on this machine."""
    monkeypatch.chdir(BACKEND)
    main = pytest.importorskip("main")
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("on", name))
    assert main.analysis_flags() == {"local_analysis": True, "analysis_available": True}


def test_the_radio_does_not_promise_an_analysis_this_node_never_makes():
    source = (BACKEND / "routers" / "player.py").read_text(encoding="utf-8")
    at = source.index("This track isn't analysed yet — play it a moment")
    assert "hardware_profile.resolve().ml_available" in source[at:at + 300]
    assert "This node analyses nothing itself" in source[at:at + 500]


# -- streaming follows the streaming library ---------------------------------------------------

@pytest.fixture
def streaming(monkeypatch):
    service = pytest.importorskip("streaming.service")
    # _proxy with them: _start keeps the stand-in below as the module's proxy
    for name, value in dict(_proxy=None, _registry=None, _enricher=None, _lyrics_enricher=None,
                            _loop=None, _refresh_task=None, _wired=False).items():
        monkeypatch.setattr(service, name, value)
    proxy = types.SimpleNamespace(track_ready_hooks=[], track_failed_hooks=[], link_admissible=None)
    monkeypatch.setattr(service, "ensure_proxy", lambda: proxy)
    monkeypatch.setattr(service, "_persist_registry", lambda registry: None)
    monkeypatch.setattr(service, "demo_runtime", lambda: False)
    observers = []
    from playback.manager import manager
    monkeypatch.setattr(manager, "subscribe_status", observers.append)
    switch = {"on": True}
    from routers import settings as settings_router
    monkeypatch.setattr(settings_router, "_read", lambda key: (
        switch["on"] if key == "discovery.phantom_layer" else None))
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("off"))
    conf = types.SimpleNamespace(
        streaming_preview_enabled=True, streaming_preview_analyze=True, ffmpeg_location=None,
        streaming_providers_dir=str(REPO / "tests" / "no-such-providers"),
        media_proxy_host="127.0.0.1", media_proxy_port=1, media_proxy_advertised_host="127.0.0.1")
    return service, switch, conf, proxy, observers


def test_streaming_starts_and_stops_with_the_streaming_library(streaming):
    service, switch, conf, proxy, observers = streaming
    switch["on"] = False
    assert service.follow_switch(conf) is False and not service.is_enabled()
    assert service.providers_preferred() == [] and proxy.track_ready_hooks == []

    switch["on"] = True
    assert service.follow_switch(conf) is True and service.is_enabled()
    # No demo channel's runtime and no plugin: nothing streams beyond the
    # library (no excerpt provider stands in since PREVIEW-OUT-1)
    assert service.providers_preferred() == [] and not service.providers_registered()
    hooks = (len(proxy.track_ready_hooks), len(proxy.track_failed_hooks), len(observers))
    assert hooks == (2, 1, 1)
    lyrics = service._lyrics_enricher
    # No model on this node: a stream's audio is not analysed, its lyrics still fetched
    assert service._enricher is None and lyrics is not None

    switch["on"] = False
    assert service.follow_switch(conf) is False and not service.is_enabled()
    assert service.get_provider() is None and lyrics._stopped
    assert service._lyrics_enricher is None

    # On again: providers again, and the proxy's hooks are not attached twice
    switch["on"] = True
    assert service.follow_switch(conf) is True
    assert (len(proxy.track_ready_hooks), len(proxy.track_failed_hooks), len(observers)) == hooks
    service.stop_enrichers()


def test_a_deployments_own_off_keeps_streaming_down_whatever_the_switch(streaming):
    service, switch, conf, proxy, _ = streaming
    conf.streaming_preview_enabled = False
    assert service.follow_switch(conf) is False and not service.is_enabled()


def test_a_stream_ready_after_the_switch_went_off_is_not_enriched(streaming):
    service, switch, conf, proxy, _ = streaming
    service.follow_switch(conf)
    switch["on"] = False
    service.follow_switch(conf)
    service._on_track_ready(types.SimpleNamespace(query=None, audio=None, provider=None))


def test_the_switchs_route_moves_streaming(db, monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    from streaming import service
    seen = []
    monkeypatch.setattr(service, "follow_switch", lambda conf: seen.append(
        settings_router._read("discovery.phantom_layer")))
    monkeypatch.setattr(settings_router, "_phantom_section", lambda: {})
    from canon import scrobbles
    monkeypatch.setattr(scrobbles, "wake", lambda: None)
    import seed_import
    monkeypatch.setattr(seed_import, "bundle_info", lambda: None)         # a tree that ships no seed
    settings_router.put_phantom_prefs(settings_router.PhantomPrefs(enabled=False))
    settings_router.put_phantom_prefs(settings_router.PhantomPrefs(enabled=True))
    assert seen == [False, True]              # asked after the write, with the new value


# -- taking without passing on -----------------------------------------------------------------

@pytest.fixture
def sync_router(db):
    router = pytest.importorskip("routers.sync")
    router.sharing_changed()
    yield router
    router.sharing_changed()


def test_a_node_takes_without_passing_on(db, sync_router):
    from fastapi import HTTPException
    assert (sync_router.sharing_enabled(), sync_router.serving_enabled()) == (True, True)
    sync_router._require_sharing()

    db.execute("INSERT INTO user_settings (key, value) VALUES ('sync.pass_on', 'false')")
    sync_router.sharing_changed()
    assert (sync_router.sharing_enabled(), sync_router.serving_enabled()) == (True, False)
    with pytest.raises(HTTPException) as refused:
        sync_router._require_sharing()
    assert refused.value.status_code == 403

    # Sharing off stops both sides, whatever the second switch says
    db.execute("UPDATE user_settings SET value = 'true' WHERE key = 'sync.pass_on'")
    db.execute("INSERT INTO user_settings (key, value) VALUES ('sync.p2p_enabled', 'false')")
    sync_router.sharing_changed()
    assert (sync_router.sharing_enabled(), sync_router.serving_enabled()) == (False, False)


def test_a_node_that_passes_nothing_on_says_nothing_of_what_it_holds(monkeypatch):
    """Both surfaces' /health: who the node is and that it does not serve —
    no dump, no slice count, no holdings summary. `sharing` is what a walker
    and a slice requester pick sources by: such a node is walked by nobody."""
    import asyncio
    from desktop.p2p import birth_cert, sync_queries
    from desktop.p2p.sync_server import SyncServer
    held = {"mb_dump": "20261101", "mb_slices": 7, "lb_dump": None, "lb_slices": 3, "lb_slices_version": "v"}
    monkeypatch.setattr(sync_queries, "holdings_summary", lambda: {"version": 4, "tracks": 100})
    monkeypatch.setattr(birth_cert, "served_certificate", lambda *a: None)
    server = SyncServer.__new__(SyncServer)
    server.node_id, server._dumps = "ab" * 32, ("20261101", None)
    server._json_response = lambda request, body: body
    server._slice_counts = lambda: (7, None, (3, "v"))
    answers = {}
    for serving in (True, False):
        server._serving_enabled = lambda: serving
        answers[serving] = asyncio.run(server.handle_health(None))
    assert answers[True]["sharing"] is True and answers[True]["mb_slices"] == 7
    assert answers[True]["holdings"] == {"version": 4, "tracks": 100}
    quiet = answers[False]
    assert quiet["sharing"] is False and quiet["node_id"] == "ab" * 32 and quiet["holdings"] is None
    assert not set(held) & set(quiet)

    p2p_app = pytest.importorskip("p2p_app")
    import p2p_identity

    async def counts():
        return held
    monkeypatch.setattr(p2p_app, "_counts", counts)
    monkeypatch.setattr(p2p_app, "node_pubkey_hex", lambda: "cd" * 32)
    monkeypatch.setattr(p2p_identity, "served_certificate", lambda settings: None)
    monkeypatch.setattr(p2p_app, "carry_queries", sync_queries)
    monkeypatch.setattr(p2p_app, "serving_enabled", lambda: True)
    loud = asyncio.run(p2p_app.health())
    assert loud["sharing"] is True and loud["mb_slices"] == 7 and loud["holdings"]["tracks"] == 100
    monkeypatch.setattr(p2p_app, "serving_enabled", lambda: False)
    quiet = asyncio.run(p2p_app.health())
    assert quiet["sharing"] is False and quiet["holdings"] is None and not set(held) & set(quiet)


def test_the_launchers_server_reads_the_same_two_sides(db, scratch_dsn):
    from desktop.p2p.sync_server import SyncServer
    server = SyncServer.__new__(SyncServer)
    server._sharing, server._serving, server._sharing_checked = True, True, 0.0
    pool = psycopg2.pool.ThreadedConnectionPool(1, 1, dsn=scratch_dsn)
    server._pool, server._pool_lock = pool, __import__("threading").Lock()
    try:
        assert server.sharing_changed() == (True, True)
        db.execute("INSERT INTO user_settings (key, value) VALUES ('sync.pass_on', 'false')")
        assert server.sharing_changed() == (True, False)
        assert server._sharing_enabled() and not server._serving_enabled()
        db.execute("INSERT INTO user_settings (key, value) VALUES ('sync.p2p_enabled', 'false')")
        assert server.sharing_changed() == (False, False)
    finally:
        pool.closeall()
    # Every route answers by the serving side; nothing below the handlers reads the taking one
    handlers = (REPO / "desktop" / "p2p" / "sync_server.py").read_text(encoding="utf-8").split(
        "    # Route handlers\n", 1)[1]
    assert handlers.count("self._serving_enabled()") == 10
    assert "self._sharing_enabled()" not in handlers


def test_the_walk_offers_a_carrier_nothing_while_it_passes_nothing_on(monkeypatch):
    from desktop.p2p import sync_queries
    from desktop.p2p.sync_walk import SyncWalk
    walk = SyncWalk("postgresql://unused", identity=lambda: None,
                    sharing_enabled=lambda: True, passing_on=lambda: False)
    offered = []

    class Conn:
        def close(self):
            pass
    monkeypatch.setattr("desktop.p2p.sync_walk._connect", lambda dsn: Conn())
    monkeypatch.setattr(sync_queries, "get_pushable_tracks",
                        lambda conn, limit, carrier=None: [{"recordings": ["11111111-1111-1111-1111-111111111111"]}])
    peer = types.SimpleNamespace(carry_offer=lambda recordings: offered.append(recordings) or {})
    assert walk._push_to_carrier(peer, set(), lambda msg: None) == 0
    assert offered == []
    # Unset, the second side is the sharing switch itself
    assert SyncWalk("postgresql://unused", identity=lambda: None,
                    sharing_enabled=lambda: True)._passing_on() is True


def test_the_sync_route_moves_the_second_switch_and_wakes_serving(db, sync_router, monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    monkeypatch.setattr(settings_router, "_sync_state", lambda: {})
    assert sync_router.serving_enabled()
    settings_router.put_sync_prefs(settings_router.SyncPrefs(pass_on=False))
    assert _settings(db) == {"sync.pass_on": False}
    sync_router.sharing_changed()        # the listener's read at its event (test_sharing_switch_db)
    assert sync_router.sharing_enabled() and not sync_router.serving_enabled()


# -- the health check's line, the weak supply ----------------------------------------------------

def test_the_images_health_check_is_served_unsigned_and_left_out_of_the_log():
    import auth_hmac
    import config
    assert config.HEALTH_PROBE_PATH in auth_hmac.WHITELIST_EXACT
    probe = config.AccessLineNotTheProbe()

    def line(path, status):
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                                 ("127.0.0.1:1", "GET", path, "1.1", status), None)
    assert not probe.filter(line("/healthz", 204))
    assert probe.filter(line("/", 200)) and probe.filter(line("/health", 200))
    assert probe.filter(line("/healthz", 500))          # a failing check is worth its line
    assert config.LOGGING_CONFIG["loggers"]["uvicorn.access"]["filters"] == [
        "access_without_query", "access_not_the_probe"]


def test_a_weak_supply_is_said_once_and_only_where_the_flag_exists(tmp_path, monkeypatch):
    import power_watch
    assert power_watch.attribute(tmp_path / "none") is None
    for name, device in (("hwmon0", "cpu_thermal"), ("hwmon1", "rpi_volt")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "name").write_text(device + "\n")
        (tmp_path / name / "in0_lcrit_alarm").write_text("0\n")
    assert power_watch.attribute(tmp_path) == tmp_path / "hwmon1" / "in0_lcrit_alarm"

    readings, waits, raised = iter(["0\n", "0\n", "1\n"]), [], []
    power_watch.watch(lambda: next(readings), lambda: waits.append(1), lambda: raised.append(1))
    assert (len(waits), raised) == (2, [1])             # blocked twice, said once, then done

    monkeypatch.setattr(power_watch, "_since", None)
    assert power_watch.notice() is None
    woken = []
    import db_pool
    monkeypatch.setattr(db_pool, "db_execute", lambda sql, *a: woken.append(sql))
    power_watch._raise()
    notice = power_watch.notice()
    assert notice["key"] == "power.undervoltage" and notice["kind"] == "warning"
    assert woken == ["NOTIFY sautium_notices"]
    settings_router = pytest.importorskip("routers.settings")
    assert "power.undervoltage" in settings_router._REPORTS
    assert "NOTICE_COPY['power.undervoltage']" in (
        BACKEND / "static" / "app-shell.js").read_text(encoding="utf-8")
