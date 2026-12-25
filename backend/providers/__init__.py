"""LLM provider registry — lazy creation and caching."""

import logging
import threading
from typing import Optional

from providers.base import BaseProvider

logger = logging.getLogger(__name__)

_providers: dict[str, BaseProvider] = {}
_initialized = False
# Held over a fill, a drop and every read: a request beside the one that
# fills the registry waits for the whole of it, never reads it half made
_lock = threading.RLock()


def reset() -> None:
    """Force `_init_providers` to re-run. Call after a CLI agent is
    installed or an API key is added in Settings — provider
    availability is otherwise cached for the process lifetime."""
    global _initialized
    with _lock:
        _initialized = False
        _providers.clear()


# A CLI agent is registered when it is installed, signed in or not. Signed
# out is a condition the agent answers with ("sign in again"), never a reason
# to drop it: an unregistered pick makes chat._resolve_provider fall through
# to another provider — another account, or a pay-as-you-go key — without a
# word. The sign-in itself is claude_code.auth / codex_cli.auth.

def _claude_code_installed() -> bool:
    try:
        import claude_code
        return claude_code.get_claude_executable() is not None
    except Exception as e:
        logger.debug(f"claude_code detection failed: {e}")
        return False


def _codex_installed() -> bool:
    try:
        import codex_cli
        return codex_cli.get_codex_executable() is not None
    except Exception as e:
        logger.debug(f"codex detection failed: {e}")
        return False


def carried() -> list[str]:
    """The providers this install can run, in the AI screen's order: the
    picker offers every one of them (an OpenAI-compatible endpoint under the
    name the environment gives it, compat_endpoint), and PUT /ai/provider
    takes no other. A CLI agent
    is carried where its CLI is here, or where the launcher can install it;
    a container without it carries none — the CPU image's variant without
    the assistant (ASSISTANT_CLI=0) carries neither, and its state machine
    says 'host_unsupported' (CLAUDE_CODE_ENABLED / CODEX_CLI_ENABLED register an
    agent for chat, but run no CLI that is not here). An API provider needs
    nothing but its key; the OpenAI-compatible endpoint is carried where the
    environment configures it. An image that fetches Claude Code at its
    first pick (agent_install) carries it before it is here."""
    from claude_code import is_launcher_mode
    import agent_install
    launcher = is_launcher_mode()
    claude_here = _claude_code_installed() or agent_install.on_demand()
    return ([pid for pid, here in (("claude_code", claude_here),
                                   ("codex", _codex_installed())) if launcher or here]
            + ["anthropic", "openai"] + (["openai_compat"] if _compat_configured() else []))


def _compat_configured() -> bool:
    """An OpenAI-compatible endpoint is the environment's alone: its URL and
    model name it."""
    from config import settings
    return bool(getattr(settings, "openai_compat_base_url", None)
                and getattr(settings, "openai_compat_model", None))


def compat_endpoint() -> Optional[dict]:
    """The OpenAI-compatible endpoint the environment configures, as the
    picker and the AI screen name it — its name and its one model — or None.
    Its key is the environment's too: the screen offers none to set."""
    if not _compat_configured():
        return None
    from config import settings
    return {"name": getattr(settings, "openai_compat_name", None) or "Custom API",
            "model": settings.openai_compat_model}


def _maybe_reset_for_cli_agents() -> None:
    """If either CLI agent's registration would change since the cache was
    built, drop the cache so the next access re-detects. Cheap enough
    to call on every entry — a few file probes: every chat request calls
    it, so nothing here may spawn a process. The test is
    _init_providers' own, env override included."""
    if not _initialized:
        return
    from config import settings
    if ("claude_code" in _providers) != (settings.claude_code_enabled or _claude_code_installed()):
        reset()
        return
    if ("codex" in _providers) != (settings.codex_cli_enabled or _codex_installed()):
        reset()


def _init_providers():
    """Initialize available providers based on configuration, under _lock."""
    global _initialized
    _maybe_reset_for_cli_agents()
    if _initialized:
        return
    _initialized = True

    # Ensure tool definitions are loaded
    from tools import ensure_definitions
    ensure_definitions()

    from config import settings

    # Claude Code (subprocess) — fact-based detection so that installing
    # it from the Web UI flips it on without a backend restart. The
    # legacy env flag still acts as an override for the corner case
    # where the user wants to force-enable it.
    if settings.claude_code_enabled or _claude_code_installed():
        from providers.claude_code import ClaudeCodeProvider
        _providers["claude_code"] = ClaudeCodeProvider()

    # OpenAI Codex (subprocess) — same fact-based detection; registered
    # after claude_code so the providers[0] fallback in
    # chat._resolve_provider keeps preferring Claude when both are there.
    if settings.codex_cli_enabled or _codex_installed():
        from providers.codex import CodexProvider
        _providers["codex"] = CodexProvider()

    # Anthropic API
    if settings.anthropic_api_key:
        from providers.anthropic_provider import AnthropicProvider
        _providers["anthropic"] = AnthropicProvider(api_key=settings.anthropic_api_key)

    # OpenAI API
    openai_key = getattr(settings, "openai_api_key", None)
    if openai_key:
        from providers.openai_provider import OpenAIProvider
        _providers["openai"] = OpenAIProvider(api_key=openai_key)

    # OpenAI-compatible custom endpoint
    compat = compat_endpoint()
    if compat is not None:
        from providers.openai_compat import OpenAICompatProvider
        _providers["openai_compat"] = OpenAICompatProvider(
            api_key=getattr(settings, "openai_compat_api_key", None) or "no-key",
            base_url=settings.openai_compat_base_url,
            model=compat["model"],
            display_name=compat["name"],
        )

    logger.info(f"Initialized LLM providers: {list(_providers.keys())}")


def get_provider(name: str) -> Optional[BaseProvider]:
    """Get a provider by name. Returns None if not available."""
    with _lock:
        _init_providers()
        return _providers.get(name)


def available_providers() -> list[dict]:
    """Return list of configured providers with their models."""
    with _lock:
        _init_providers()
        registered = list(_providers.items())
    result = []
    for pid, provider in registered:
        result.append({
            "id": pid,
            "name": provider.display_name,
            "models": provider.models(),
        })
    return result


def complete_text(name: str, prompt: str, system_prompt: str,
                  model: Optional[str] = None, timeout: int = 60) -> Optional[str]:
    """One call, text in and text out, on provider `name`. Claude Code and
    the API providers offer the model no tool; codex offers no MCP server,
    shell or web, and keeps only the tools its harness cannot drop, inside
    its read-only sandbox (codex_runner.call_codex_oneshot). The work
    nobody watches — chat titles, mix names, AI canon — runs through here
    and nowhere else. Returns the answer; None when the provider is not
    registered or a CLI call failed (it logs why). An API provider's own
    error propagates."""
    provider = get_provider(name)
    if provider is None:
        return None
    if name == "claude_code":
        from claude_code_runner import TEXT, call_claude_code
        res = call_claude_code(prompt, system_prompt, model=model,
                               timeout_seconds=timeout, tools=TEXT)
        return None if res["is_error"] else res["answer"]
    if name == "codex":
        from codex_runner import TITLE_MODEL, call_codex_oneshot
        return call_codex_oneshot(prompt, system_prompt, model=model or TITLE_MODEL,
                                  timeout_seconds=timeout)
    return provider.complete(prompt, system_prompt, model, timeout)
