"""Anthropic API provider with agentic tool-use loop."""

import json
import logging
import time
from typing import Any, Iterator, Optional

from providers.base import (
    TOO_MANY_STEPS,
    TOOK_TOO_LONG,
    BaseProvider,
    IncompleteReply,
    ProviderMessage,
    ReplyEnd,
    StreamDone,
    StreamEvent,
    TextDelta,
    ToolStart,
    TurnEnd,
)

logger = logging.getLogger(__name__)

MAX_ITERATIONS = 15
TIMEOUT_SECONDS = 120

# What one answer may write, the model's thinking counted in it: Sonnet 5
# thinks unless it is told not to, so a limit sized for the words alone cuts
# them. A bound on a run-away answer, far above a real one; both models take
# twice as much and more. A streamed request may ask for it; the SDK refuses
# one that is not streamed above ~21,000 (it could run past ten minutes).
MAX_TOKENS = 32000
MAX_TOKENS_ONE_SHOT = 16000

# How the model's own stop reasons end a reply. `tool_use` is not among them:
# the turn goes on.
_ENDS = {
    "end_turn": ReplyEnd.WHOLE,
    "stop_sequence": ReplyEnd.WHOLE,
    "max_tokens": ReplyEnd.CUT,
    "model_context_window_exceeded": ReplyEnd.CUT,
    "refusal": ReplyEnd.DECLINED,
}


def _reply_end(stop_reason: Optional[str]) -> ReplyEnd:
    end = _ENDS.get(stop_reason)
    if end is None:
        logger.warning(f"Anthropic ended a reply for a reason unknown here: {stop_reason!r}")
        return ReplyEnd.WHOLE
    return end


def _humanize_error(exc: Exception) -> tuple[str, Optional[dict]]:
    """Pull (message, action) out of an Anthropic SDK exception.

    `str(exc)` from the SDK looks like
        `Error code: 400 - {'type': 'error', 'error': {...message: 'X'}}`
    — readable for engineers, not for users. The SDK exposes the same
    message under `.message`/`.body['error']['message']`; preferring it
    drops the HTTP code, the dict noise and the request_id, leaving
    just 'Your credit balance is too low …'.

    When the failure is something the user can fix with a single click
    (top up balance, rotate the key) we also return an `action` dict
    so the chat UI can render a clickable link."""
    # Priority order: the parsed `body['error']['message']` is the only
    # clean source. `.message` and str(exc) both look like
    # `Error code: 400 - {dict}` because the SDK formats them via
    # __init__ — using them first means we re-emit the raw payload.
    msg = ""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            m = err.get("message")
            if isinstance(m, str) and m.strip():
                msg = m.strip()
    if not msg:
        # SDK exceptions that don't carry a body — typically network
        # errors. `.message` may still be human-readable here, just
        # less specific.
        direct = getattr(exc, "message", None)
        if isinstance(direct, str) and direct.strip():
            msg = direct.strip()
    if not msg:
        msg = str(exc).strip() or "Anthropic API call failed"

    # Map known classes of Anthropic errors to concrete next steps. We
    # match on the SDK exception class first (most reliable), then fall
    # back to keyword sniffing in the message text for cases where the
    # SDK only raises a generic APIError.
    low = msg.lower()
    name = type(exc).__name__
    if "credit balance" in low or "billing" in low or "insufficient" in low:
        return msg, {
            "label": "Top up balance",
            "url": "https://console.anthropic.com/settings/billing",
        }
    if name == "AuthenticationError" or "api key" in low or "401" in low:
        return msg, {
            "label": "Manage API keys",
            "url": "https://console.anthropic.com/settings/keys",
        }
    if name == "RateLimitError" or "rate limit" in low or "429" in low:
        return msg, {
            "label": "View rate limits",
            "url": "https://docs.anthropic.com/en/api/rate-limits",
        }
    return msg, None


class AnthropicProvider(BaseProvider):
    """Provider using Anthropic SDK with tool calling."""

    name = "anthropic"
    display_name = "Anthropic API"

    def __init__(self, api_key: str):
        self._api_key = api_key
        self._client = None

    def _get_client(self):
        if self._client is None:
            import anthropic
            from desktop import tls_trust
            self._client = anthropic.Anthropic(
                api_key=self._api_key,
                http_client=anthropic.DefaultHttpxClient(verify=tls_trust.context()))
        return self._client

    def models(self) -> list[str]:
        # Current-generation ids carry no date suffix. Order matters:
        # models[0] is the chat default, models[-1] is the cheap tier
        # title generation picks (chat.generate_title).
        return ["claude-sonnet-5", "claude-haiku-4-5"]

    def complete(self, prompt: str, system_prompt: str, model: Optional[str] = None,
                 timeout: float = 60) -> str:
        use_model = model if model in self.models() else self.models()[0]
        response = self._get_client().messages.create(
            model=use_model,
            max_tokens=MAX_TOKENS_ONE_SHOT,
            timeout=timeout,
            system=system_prompt,
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(block.text for block in response.content if block.type == "text")
        if _reply_end(response.stop_reason) is not ReplyEnd.WHOLE or not text.strip():
            raise IncompleteReply(f"{use_model} gave no whole answer (stop reason: {response.stop_reason})")
        return text

    def chat_stream(
        self,
        message: str,
        history: Optional[list[ProviderMessage]] = None,
        system_prompt: str = "",
        model: Optional[str] = None,
        turn: Optional[TurnEnd] = None,
    ) -> Iterator[StreamEvent]:
        """Yields `TextDelta`s as the model produces tokens, `ToolStart`
        whenever the model invokes a tool, and ends with `StreamDone`. Tools
        run synchronously between the model's calls — only token generation
        is streamed. Once `turn` has ended it stops before its next model
        call and before each tool."""
        from tools.converters import to_anthropic_tools
        from tools.executor import execute_tool
        from tools import REGISTRY

        client = self._get_client()
        use_model = model if model in self.models() else self.models()[0]
        tools = to_anthropic_tools(REGISTRY)

        messages: list[dict[str, Any]] = []
        if history:
            for m in history:
                messages.append({"role": m.role, "content": m.content})
        messages.append({"role": "user", "content": message})

        tool_calls_count = 0
        start_time = time.time()

        turn = turn or TurnEnd()

        for iteration in range(MAX_ITERATIONS):
            if turn.ended:
                return
            if time.time() - start_time > TIMEOUT_SECONDS:
                logger.warning("Anthropic provider timeout reached")
                yield StreamDone(
                    model=use_model, provider=self.name,
                    tool_calls_count=tool_calls_count,
                    error=TOOK_TOO_LONG,
                )
                return

            try:
                stream_ctx = client.messages.stream(
                    model=use_model,
                    max_tokens=MAX_TOKENS,
                    system=system_prompt,
                    tools=tools,
                    messages=messages,
                )
            except Exception as e:
                logger.error(f"Anthropic API error: {e}")
                msg, action = _humanize_error(e)
                yield StreamDone(
                    model=use_model, provider=self.name,
                    tool_calls_count=tool_calls_count,
                    error=msg, error_action=action,
                )
                return

            try:
                with stream_ctx as stream:
                    for event in stream:
                        et = getattr(event, "type", None)
                        if et == "content_block_start":
                            cb = getattr(event, "content_block", None)
                            if cb is not None and getattr(cb, "type", None) == "tool_use":
                                tool_calls_count += 1
                                yield ToolStart(name=getattr(cb, "name", "tool"))
                        elif et == "content_block_delta":
                            delta = getattr(event, "delta", None)
                            if delta is not None and getattr(delta, "type", None) == "text_delta":
                                text = getattr(delta, "text", "")
                                if text:
                                    yield TextDelta(text=text)
                        # input_json_delta / message_delta / message_stop are
                        # not surfaced to the UI — we wait for the final
                        # message via `get_final_message()` below.

                    final_msg = stream.get_final_message()
            except Exception as e:
                logger.error(f"Anthropic streaming error: {e}")
                msg, action = _humanize_error(e)
                yield StreamDone(
                    model=use_model, provider=self.name,
                    tool_calls_count=tool_calls_count,
                    error=msg, error_action=action,
                )
                return

            if final_msg.stop_reason != "tool_use":
                yield StreamDone(
                    model=use_model, provider=self.name,
                    tool_calls_count=tool_calls_count,
                    ended=_reply_end(final_msg.stop_reason),
                )
                return

            # The answer goes back as it came, its thinking blocks included:
            # the model works on from them, and the API takes them unchanged.
            messages.append({"role": "assistant", "content": final_msg.content})

            tool_results = []
            for block in final_msg.content:
                if block.type == "tool_use":
                    if turn.ended:
                        return
                    logger.info(
                        f"Tool call [{iteration+1}]: {block.name}({json.dumps(block.input)[:200]})"
                    )
                    result = execute_tool(block.name, block.input)
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": result,
                    })
            messages.append({"role": "user", "content": tool_results})

        yield StreamDone(
            model=use_model, provider=self.name,
            tool_calls_count=tool_calls_count,
            error=TOO_MANY_STEPS,
        )
