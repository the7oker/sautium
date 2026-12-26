"""OpenAI API provider with agentic tool-use loop."""

import json
import logging
import time
from typing import Any, Iterator, Optional
from urllib.parse import urlsplit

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

# What one answer may write, a model's reasoning counted in it: OpenAI's own
# advice for a reasoning model. Not more: its rate limits count the number a
# request asks for, not the one it uses.
MAX_COMPLETION_TOKENS = 25000

# How a finish reason ends a reply. A stream that names none (an endpoint
# that speaks this API loosely) is taken as whole.
_ENDS = {"length": ReplyEnd.CUT, "content_filter": ReplyEnd.DECLINED}


def _humanize_error(exc: Exception) -> tuple[str, Optional[dict]]:
    """Mirror of anthropic_provider._humanize_error for OpenAI SDK
    exceptions. The SDK formats `str(exc)` as
        `Error code: 429 - {'error': {'message': 'X', ...}}`
    — readable for engineers, not for users. body['error']['message']
    is the clean source.

    Maps insufficient_quota / authentication / rate_limit to concrete
    next-step links so the chat UI can show 'Top up credits →'
    instead of dropping the user on docs."""
    import ast
    import re

    msg = ""
    err_code = ""
    err_type = ""

    # 1. Preferred path: APIStatusError.body is a parsed dict.
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            m = err.get("message")
            if isinstance(m, str) and m.strip():
                msg = m.strip()
            err_code = (err.get("code") or "").lower()
            err_type = (err.get("type") or "").lower()

    # 2. Fallback: extract the dict literal from `str(exc)` and parse
    # it. We hit this when the SDK doesn't surface a dict in .body —
    # eg. some streaming code paths, or third-party wrappers — but
    # str(exc) reliably starts with "Error code: N - {...}".
    if not msg:
        text = str(exc)
        match = re.search(r"Error code:\s*\d+\s*-\s*(\{.*\})", text, re.DOTALL)
        if match:
            try:
                parsed = ast.literal_eval(match.group(1))
                if isinstance(parsed, dict):
                    err = parsed.get("error")
                    if isinstance(err, dict):
                        m = err.get("message")
                        if isinstance(m, str) and m.strip():
                            msg = m.strip()
                        if not err_code:
                            err_code = (err.get("code") or "").lower()
                        if not err_type:
                            err_type = (err.get("type") or "").lower()
            except (ValueError, SyntaxError):
                pass

    if not msg:
        # Last resort — `.message` from the SDK base class. Often the
        # same `Error code: N - {...}` text but occasionally cleaner.
        direct = getattr(exc, "message", None)
        if isinstance(direct, str) and direct.strip():
            msg = direct.strip()
    if not msg:
        msg = str(exc).strip() or "OpenAI API call failed"

    low = msg.lower()
    name = type(exc).__name__
    if (err_code == "insufficient_quota" or err_type == "insufficient_quota"
            or "quota" in low or "billing" in low or "credit" in low):
        return msg, {
            "label": "Top up credits",
            "url": "https://platform.openai.com/account/billing",
        }
    if (name == "AuthenticationError" or err_code == "invalid_api_key"
            or "invalid api key" in low or "401" in low):
        return msg, {
            "label": "Manage API keys",
            "url": "https://platform.openai.com/api-keys",
        }
    if name == "RateLimitError" or "rate limit" in low or "429" in low:
        return msg, {
            "label": "View rate limits",
            "url": "https://platform.openai.com/docs/guides/rate-limits",
        }
    return msg, None


class OpenAIProvider(BaseProvider):
    """Provider using OpenAI SDK with function calling."""

    name = "openai"
    display_name = "OpenAI"

    def __init__(self, api_key: str, base_url: Optional[str] = None):
        self._api_key = api_key
        self._base_url = base_url
        self._client = None

    def _get_client(self):
        if self._client is None:
            import openai
            from desktop import proxies, tls_trust
            kwargs: dict[str, Any] = {"api_key": self._api_key}
            if self._base_url:
                kwargs["base_url"] = self._base_url
            # a model server of the owner's own (LM Studio, Ollama) is asked past any proxy
            beside = bool(self._base_url) and proxies.near(urlsplit(self._base_url).hostname or "")
            self._client = openai.OpenAI(
                http_client=openai.DefaultHttpxClient(verify=tls_trust.context(), trust_env=not beside),
                **kwargs)
        return self._client

    def _bounds(self, tools: bool) -> dict[str, Any]:
        """What bounds one request, in the words OpenAI's own models take:
        they refuse `max_tokens` (a 400), and on Chat Completions a call that
        offers tools takes no reasoning effort but "none" — left unsaid it is
        the model's default, and refused."""
        bounds: dict[str, Any] = {"max_completion_tokens": MAX_COMPLETION_TOKENS}
        if tools:
            bounds["reasoning_effort"] = "none"
        return bounds

    def models(self) -> list[str]:
        # Order matters: models[0] is the chat default, models[-1] is
        # the cheap tier title generation picks. Same slugs the Codex
        # CLI uses — verified present in this key's /v1/models.
        return ["gpt-5.6-terra", "gpt-5.6-luna"]

    def complete(self, prompt: str, system_prompt: str, model: Optional[str] = None,
                 timeout: float = 60) -> str:
        use_model = model if model in self.models() else self.models()[0]
        response = self._get_client().chat.completions.create(
            model=use_model,
            timeout=timeout,
            messages=[{"role": "system", "content": system_prompt},
                      {"role": "user", "content": prompt}],
            **self._bounds(tools=False),
        )
        choice = response.choices[0]
        text = choice.message.content or ""
        if (choice.finish_reason in _ENDS or getattr(choice.message, "refusal", None)
                or not text.strip()):
            raise IncompleteReply(f"{use_model} gave no whole answer (finish reason: {choice.finish_reason})")
        return text

    def chat_stream(
        self,
        message: str,
        history: Optional[list[ProviderMessage]] = None,
        system_prompt: str = "",
        model: Optional[str] = None,
        turn: Optional[TurnEnd] = None,
    ) -> Iterator[StreamEvent]:
        """OpenAI's streaming API delivers text and tool-call fragments
        interleaved across iterations of the tool-use loop. We forward text
        fragments live and assemble tool calls per iteration before
        executing them. Once `turn` has ended it stops before its next model
        call and before each tool.
        """
        from tools.converters import to_openai_tools
        from tools.executor import execute_tool
        from tools import REGISTRY

        client = self._get_client()
        use_model = model if model in self.models() else self.models()[0]
        tools = to_openai_tools(REGISTRY)

        messages: list[dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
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
                logger.warning("OpenAI provider timeout reached")
                yield StreamDone(
                    model=use_model, provider=self.name,
                    tool_calls_count=tool_calls_count,
                    error=TOOK_TOO_LONG,
                )
                return

            try:
                stream = client.chat.completions.create(
                    model=use_model, messages=messages, tools=tools, stream=True,
                    **self._bounds(tools=True))
            except Exception as e:
                logger.error(f"OpenAI API error: {e}")
                msg, action = _humanize_error(e)
                yield StreamDone(
                    model=use_model, provider=self.name,
                    tool_calls_count=tool_calls_count,
                    error=msg, error_action=action,
                )
                return

            # Per-iteration accumulators. OpenAI delivers tool calls in
            # fragments keyed by index; we stitch them together so we
            # can execute them after `finish_reason` arrives.
            tool_call_acc: dict[int, dict[str, Any]] = {}
            content_acc = ""
            tool_names_yielded: set[int] = set()
            finish_reason: Optional[str] = None
            declined = False

            try:
                for chunk in stream:
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    delta = choice.delta

                    if getattr(delta, "content", None):
                        content_acc += delta.content
                        yield TextDelta(text=delta.content)

                    if getattr(delta, "refusal", None):
                        declined = True
                        yield TextDelta(text=delta.refusal)

                    if getattr(delta, "tool_calls", None):
                        for tc_delta in delta.tool_calls:
                            idx = tc_delta.index
                            slot = tool_call_acc.setdefault(idx, {
                                "id": "", "name": "", "arguments": "",
                            })
                            if tc_delta.id:
                                slot["id"] += tc_delta.id
                            fn = getattr(tc_delta, "function", None)
                            if fn is not None:
                                if fn.name:
                                    slot["name"] += fn.name
                                if fn.arguments:
                                    slot["arguments"] += fn.arguments
                            # Announce the tool the moment we have its name.
                            if slot["name"] and idx not in tool_names_yielded:
                                tool_calls_count += 1
                                tool_names_yielded.add(idx)
                                yield ToolStart(name=slot["name"])

                    if choice.finish_reason:
                        finish_reason = choice.finish_reason
            except Exception as e:
                logger.error(f"OpenAI streaming error: {e}")
                msg, action = _humanize_error(e)
                yield StreamDone(
                    model=use_model, provider=self.name,
                    tool_calls_count=tool_calls_count,
                    error=msg, error_action=action,
                )
                return

            if finish_reason != "tool_calls" or not tool_call_acc:
                yield StreamDone(
                    model=use_model, provider=self.name,
                    tool_calls_count=tool_calls_count,
                    ended=ReplyEnd.DECLINED if declined else _ENDS.get(finish_reason, ReplyEnd.WHOLE),
                )
                return

            # Assemble assistant message with tool calls and execute them.
            ordered_calls = [tool_call_acc[i] for i in sorted(tool_call_acc.keys())]
            assistant_msg = {
                "role": "assistant",
                "content": content_acc or None,
                "tool_calls": [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": tc["arguments"] or "{}",
                        },
                    }
                    for tc in ordered_calls
                ],
            }
            messages.append(assistant_msg)

            for tc in ordered_calls:
                if turn.ended:
                    return
                fn_name = tc["name"]
                try:
                    fn_args = json.loads(tc["arguments"]) if tc["arguments"] else {}
                except json.JSONDecodeError:
                    fn_args = {}
                logger.info(
                    f"Tool call [{iteration+1}]: {fn_name}({json.dumps(fn_args)[:200]})"
                )
                result = execute_tool(fn_name, fn_args)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result,
                })

        yield StreamDone(
            model=use_model, provider=self.name,
            tool_calls_count=tool_calls_count,
            error=TOO_MANY_STEPS,
        )
