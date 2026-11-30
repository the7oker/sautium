"""B-220 (WEB-FIXES-1): the AI screen is told which providers this install
carries, and the node takes no other pick. The Pi's CPU image carries Claude
Code alone, yet its screen offered "OpenAI Codex (subscription)" and the pick
came back as Claude Code without a word (the master, 2026-11-30). A CLI agent
is carried where its CLI is here or the launcher can install it; an API
provider always. A pick the install does not carry that the settings hold
already — restored from another node's — stays as it is, for the screen to
say why. Through the routes' functions on a real PostgreSQL built from the
migrations."""

import sys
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
