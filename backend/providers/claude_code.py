"""Claude Code provider — wraps existing subprocess-based Claude Code runner."""

import logging
from typing import Iterator, Optional

from providers.base import BaseProvider, ProviderMessage, StreamEvent, TurnEnd

logger = logging.getLogger(__name__)


class ClaudeCodeProvider(BaseProvider):
    """Provider that uses Claude Code CLI (subprocess) with MCP tools."""

    name = "claude_code"
    display_name = "Claude Code"

    def models(self) -> list[str]:
        return ["sonnet", "haiku"]

    def chat_stream(
        self,
        message: str,
        history: Optional[list[ProviderMessage]] = None,
        system_prompt: str = "",
        model: Optional[str] = None,
        turn: Optional[TurnEnd] = None,
    ) -> Iterator[StreamEvent]:
        # Sentinel: this provider is registered for `available_providers()`
        # but the chat router routes its work through the subprocess
        # streamer (`call_claude_code_stream`) directly — Claude Code
        # tracks its own session id, which the registry has no way to
        # carry. The router special-cases `claude_code` for this reason.
        raise NotImplementedError(
            "ClaudeCodeProvider.chat_stream() is not used. The chat router "
            "dispatches Claude Code via call_claude_code_stream()."
        )

    def complete(self, prompt: str, system_prompt: str, model: Optional[str] = None) -> str:
        raise NotImplementedError(
            "ClaudeCodeProvider.complete() is not used: providers.complete_text "
            "runs the CLI's text profile."
        )
