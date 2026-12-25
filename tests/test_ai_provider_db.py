"""B-220 (WEB-FIXES-1): the AI screen is told which providers this install
carries, and the node takes no other pick. The Pi's CPU image carries Claude
Code alone, yet its screen offered "OpenAI Codex (subscription)" and the pick
came back as Claude Code without a word (the master, 2026-11-30). A CLI agent
is carried where its CLI is here or the launcher can install it; an API
provider always. A pick the install does not carry that the settings hold
already — restored from another node's — stays as it is, for the screen to
say why. Through the routes' functions on a real PostgreSQL built from the
migrations.

B-227 (WEB-STREAMS-1): the OpenAI-compatible endpoint the environment
configures is the screen's to show and to pick again — its name, its one
model, its key the environment's — and a pick stored under the Anthropic API's
old name is renamed once, so every reader takes the row as it is stored."""

import sys
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import urlparse

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")

import claude_code  # noqa: E402
import codex_cli  # noqa: E402
import db_migrate  # noqa: E402
import db_pool  # noqa: E402
import providers  # noqa: E402
from config import settings  # noqa: E402
from routers import settings as settings_router  # noqa: E402


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """The settings routes over this module's database, no AI picked, no
    key in the environment, and an install `node.carries(...)` describes:
    which CLIs are here, and whether it is the launcher."""
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    for key in ("anthropic_api_key", "openai_api_key", "openai_compat_base_url", "openai_compat_model"):
        monkeypatch.setattr(settings, key, None)
    db_pool.close_pool()
    with psycopg2.connect(scratch_dsn) as c, c.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key LIKE 'ai.%%'")

    class Install:
        def carries(self, *clis: str, launcher: bool = False) -> None:
            monkeypatch.setattr(providers, "_claude_code_installed", lambda: "claude" in clis)
            monkeypatch.setattr(providers, "_codex_installed", lambda: "codex" in clis)
            monkeypatch.setattr(claude_code, "is_launcher_mode", lambda: launcher)
            # what the agents' own state machines say of such an install, no CLI asked
            for cli, name in ((claude_code, "claude"), (codex_cli, "codex")):
                monkeypatch.setattr(cli, "get_state", lambda fresh=False, here=name in clis: (
                    "not_authed" if here or launcher else "host_unsupported"))
            providers.reset()

        def pick(self) -> str:
            return settings_router._read("ai.provider")

    yield Install()
    providers.reset()
    db_pool.close_pool()


@pytest.mark.parametrize("clis, launcher, carried", [
    (("claude",), False, ["claude_code", "anthropic", "openai"]),            # the CPU image (Pi, Mac)
    (("claude", "codex"), False, ["claude_code", "codex", "anthropic", "openai"]),   # the CUDA image
    ((), False, ["anthropic", "openai"]),                                    # set up with no assistant
    ((), True, ["claude_code", "codex", "anthropic", "openai"]),             # the launcher installs either
])
def test_the_screen_is_told_what_this_install_carries(node, clis, launcher, carried):
    node.carries(*clis, launcher=launcher)
    assert settings_router._ai_state()["providers"] == carried


def test_an_openai_compatible_endpoint_is_carried_where_the_environment_configures_it(node, monkeypatch):
    node.carries("claude")
    monkeypatch.setattr(settings, "openai_compat_base_url", "http://llm.test/v1")
    monkeypatch.setattr(settings, "openai_compat_model", "local-model")
    assert settings_router._ai_state()["providers"][-1] == "openai_compat"
    monkeypatch.setattr(settings, "openai_compat_model", None)
    assert "openai_compat" not in settings_router._ai_state()["providers"]


def test_a_pick_this_install_does_not_carry_is_refused_and_changes_nothing(node):
    node.carries("claude")
    assert settings_router.put_ai_provider(settings_router.AiProviderUpdate(provider="claude_code")) \
        == {"provider": "claude_code"}
    with pytest.raises(settings_router.HTTPException) as refused:
        settings_router.put_ai_provider(settings_router.AiProviderUpdate(provider="codex"))
    assert refused.value.status_code == 409
    assert refused.value.detail == "This install does not carry that assistant."
    assert node.pick() == "claude_code"
    # an API provider needs nothing but its key
    assert settings_router.put_ai_provider(settings_router.AiProviderUpdate(provider="anthropic")) \
        == {"provider": "anthropic"}
    assert node.pick() == "anthropic"


def test_a_pick_restored_from_another_node_stays_for_the_screen_to_say_why(node):
    node.carries("claude", "codex")
    settings_router.put_ai_provider(settings_router.AiProviderUpdate(provider="codex"))
    node.carries("claude")                        # the settings arrive on the Pi
    said = settings_router._ai_state()
    assert said["provider"] == "codex"
    assert "codex" not in said["providers"]


# -- B-227 ---------------------------------------------------------------------------------------

def _compat(monkeypatch, name="Lab LLM"):
    monkeypatch.setattr(settings, "openai_compat_base_url", "http://llm.test/v1")
    monkeypatch.setattr(settings, "openai_compat_model", "local-model")
    monkeypatch.setattr(settings, "openai_compat_name", name)


def test_the_endpoint_the_environment_configures_is_named_picked_and_says_its_key_is_the_installs(
        node, monkeypatch):
    """A node seeded with the endpoint switches away and back from the
    screen; picked, it says its name and model, and its key as set up with
    this install — no key to set (it would have been stored for nothing)."""
    node.carries("claude")
    _compat(monkeypatch)
    settings_router.put_ai_provider(settings_router.AiProviderUpdate(provider="openai_compat"))
    settings_router.put_ai_provider(settings_router.AiProviderUpdate(provider="anthropic"))
    assert settings_router.put_ai_provider(settings_router.AiProviderUpdate(provider="openai_compat")) \
        == {"provider": "openai_compat"}
    said = settings_router._ai_state()
    assert said["compat"] == {"name": "Lab LLM", "model": "local-model"}
    assert said["auth_state"] == "environment" and said["masked_key"] is None
    # the AI canonization runs on the endpoint (ai_canon._provider): offered, off until asked
    assert said["canonization"]["available"] and not said["canonization"]["free"]
    assert providers.get_provider("openai_compat").display_name == "Lab LLM"


def test_an_endpoint_this_install_does_not_configure_has_no_name_and_no_key_state(node, monkeypatch):
    node.carries("claude")
    _compat(monkeypatch)
    settings_router.put_ai_provider(settings_router.AiProviderUpdate(provider="openai_compat"))
    monkeypatch.setattr(settings, "openai_compat_base_url", None)     # the settings arrive elsewhere
    said = settings_router._ai_state()
    assert said["provider"] == "openai_compat" and "openai_compat" not in said["providers"]
    assert said["compat"] is None and said["auth_state"] == "not_authenticated"


def test_a_pick_under_the_anthropic_apis_old_name_is_renamed_once(node, scratch_dsn):
    with psycopg2.connect(scratch_dsn) as c, c.cursor() as cur:
        cur.execute("""INSERT INTO user_settings (key, value) VALUES ('ai.provider', '"claude"')""")
    node.carries("claude")
    assert settings_router._ai_state()["provider"] == "claude"          # the row as it was stored
    conn = psycopg2.connect(scratch_dsn)
    try:
        assert db_migrate._rename_ai_provider(conn) == 1
        assert db_migrate._rename_ai_provider(conn) == 0                # nothing left to rename
    finally:
        conn.close()
    said = settings_router._ai_state()
    assert said["provider"] == "anthropic" and said["provider"] in said["providers"]


def test_the_install_time_pick_under_the_old_name_is_seeded_under_the_registrys(node, monkeypatch):
    node.carries("claude")
    monkeypatch.setattr(settings, "default_provider", "claude")
    settings_router.seed_ai_provider_from_env()
    assert node.pick() == "anthropic"


def test_the_step_runs_once_a_database_before_the_rest():
    import inspect
    source = inspect.getsource(db_migrate.apply_pending)
    assert source.index('"ai_provider_name_v1"') < source.index('"hqp_choice_v1"')


def test_a_request_beside_the_first_waits_for_the_whole_registry(node, monkeypatch):
    """The chat's requests run side by side: the second read the registry the
    first was still filling, and was told that no provider is configured."""
    import tools
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    node.carries()
    filling, go = threading.Event(), threading.Event()
    monkeypatch.setattr(tools, "ensure_definitions", lambda: (filling.set(), go.wait(30)))
    with ThreadPoolExecutor(2) as requests:
        first = requests.submit(providers.available_providers)
        assert filling.wait(30)
        second = requests.submit(providers.get_provider, "anthropic")
        assert not wait([second], timeout=0.3).done
        go.set()
        assert [p["id"] for p in first.result(30)] == ["anthropic"] and second.result(30) is not None
