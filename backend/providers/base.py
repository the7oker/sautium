"""Base classes for LLM providers."""

import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterator, Optional


@dataclass
class ProviderMessage:
    """A single message in chat history."""
    role: str  # "user" or "assistant"
    content: str


class ReplyEnd(str, Enum):
    """How an assistant's reply ended: chat_messages.ended, the `reply_end`
    enum of the database. The fact alone; what follows from it — which
    replies go back to the model as history — is routers/chat's one rule."""
    WHOLE = "whole"
    CUT = "cut"              # stopped after its words began: a length limit, an error, a sign-out
    DECLINED = "declined"    # the model or its provider's filter would not answer
    EMPTY = "empty"          # the turn ended with nothing written
    FAILED = "failed"        # an error, or a sign-out, before a word came


class IncompleteReply(RuntimeError):
    """A one-shot call (`complete`) whose answer is not the whole of one: cut
    at the length limit, declined, or empty. Its caller works on the answer
    as data, where half of one reads as a decision."""


# What a turn stopped by the node's own bounds says (StreamDone.error)
TOOK_TOO_LONG = "The assistant took too long over this reply and was stopped. Ask again, or ask for less at once."
TOO_MANY_STEPS = ("The assistant kept looking things up without finishing its reply, and was stopped. "
                  "Ask for less at once.")


# ---------------------------------------------------------------------------
# Streaming events — yielded by `BaseProvider.chat_stream`. The chat router
# transcodes them into SSE events for the browser. Keeping the shape
# narrow (text deltas + tool starts + a final "done" with metadata) lets
# every provider pick the closest natural granularity without contorting
# its SDK.
# ---------------------------------------------------------------------------

@dataclass
class StreamEvent:
    """Marker base class for provider stream events."""


@dataclass
class TextDelta(StreamEvent):
    """A chunk of generated assistant text. Multiple TextDeltas may
    arrive across iterations of a tool-use loop; the chat router
    concatenates them and runs the marker filter live so prose
    streams to the UI while the trailing `[SAUTIUM_BLOCKS]` payload is
    redirected into a structured `blocks` event."""
    text: str


@dataclass
class ToolStart(StreamEvent):
    """A tool call has started. Informational — the chat router
    forwards this so the UI can show a transient "searching tracks…"
    indicator. Tool execution itself happens inside the provider."""
    name: str


@dataclass
class StreamDone(StreamEvent):
    """Final event of a stream. Carries everything the chat router
    needs to persist the assistant message and close the SSE. `ended` is
    what the model's own stop said: WHOLE, CUT at a length limit or
    DECLINED; an `error`, and a turn that wrote nothing, are the chat
    router's to tell (chat._reply_as_kept)."""
    model: str = ""
    provider: str = ""
    tool_calls_count: int = 0
    ended: ReplyEnd = ReplyEnd.WHOLE
    # CLI agents (claude_code, codex): the agent-side resume handle.
    # `provider` tells the chat router which chat_sessions column it
    # belongs to (claude_session_id vs codex_thread_id).
    agent_session_id: Optional[str] = None
    error: Optional[str] = None
    # When the provider knows what concrete action the user can take to
    # fix `error` (top up balance, rotate the API key, wait out a rate
    # limit page) the chat UI renders this as a clickable link under
    # the error bubble. None means "no actionable next step".
    error_action: Optional[dict] = None  # {"label": str, "url": str}


class TurnEnd:
    """A chat turn's end from outside it: the token that started it signed
    out (routers/chat._turns_follow_grant, B-456). An API provider asks it
    before its next model call and before each tool (`ended`) and stops; a
    CLI's whole process tree — the CLI and the MCP servers it starts, whose
    tools reach the backend under the host's key — is killed at once by
    what its spawn left here (`runs`), and its runner learns it when its
    process is waited for (`ran`). A turn stopped so yields no StreamDone:
    its end is the chat's to say. One whose last word came before its end
    ran to its end (`finish`: its runner ends what is left of it). Before, a
    device signed out mid-turn had the turn it asked for run to its end, its
    tools included."""

    def __init__(self):
        self._lock = threading.Lock()
        self._kill: Optional[Callable[[], bool]] = None
        self._close: Optional[Callable[[], None]] = None
        self._killed = False
        self.reason: Optional[str] = None

    @property
    def ended(self) -> bool:
        return self.reason is not None

    def end(self, reason: str) -> bool:
        """The turn ends for `reason`, its process tree killed if it has
        one: True, or False for one ended already. The kill is under the
        lock `ran` takes, so no tree is killed after its runner's `ran`."""
        with self._lock:
            if self.reason is not None:
                return False
            self.reason = reason
            if self._kill is not None:
                self._killed = self._kill()
        return True

    def runs(self, kill: Callable[[], bool], close: Callable[[], None]) -> None:
        """The turn's process is up: `kill` ends its tree — now, if the turn
        ended before it was — True when it did (False for a process that
        had ended already), and `close` lets go of what holds the tree once
        the process is waited for (`ran`)."""
        with self._lock:
            self._kill, self._close, self._killed = kill, close, False
            if self.reason is not None:
                self._killed = kill()

    def finish(self) -> None:
        """The turn's last word came: its process tree is ended now, not
        waited out. The turn's own end, not one from outside: `ran` says
        nothing killed it, and an `end` after it finds nothing to kill."""
        with self._lock:
            if self._kill is not None and self._kill():
                self._kill = None

    def ran(self) -> bool:
        """The turn's process was waited for: nothing of it is left to kill.
        True when the turn's end killed it."""
        with self._lock:
            close, self._kill, self._close = self._close, None, None
            killed = self._killed
        if close is not None:
            close()
        return killed


class BaseProvider(ABC):
    """Abstract base for LLM providers."""

    name: str = "base"
    display_name: str = "Base"

    @abstractmethod
    def models(self) -> list[str]:
        """Return list of available model identifiers."""
        ...

    @abstractmethod
    def complete(self, prompt: str, system_prompt: str, model: Optional[str] = None,
                 timeout: float = 60) -> str:
        """One request, text in and text out: no tool is offered to the
        model; `timeout` bounds the request. The work nobody watches —
        titles, AI canon — runs on this (providers.complete_text), never on
        chat_stream(). Raises IncompleteReply for an answer that is not
        whole."""
        ...

    @abstractmethod
    def chat_stream(
        self,
        message: str,
        history: Optional[list[ProviderMessage]] = None,
        system_prompt: str = "",
        model: Optional[str] = None,
        turn: Optional[TurnEnd] = None,
    ) -> Iterator[StreamEvent]:
        """Stream a chat response as a sequence of `StreamEvent`s, its tools
        run between the model's calls; a provider stops at its next step once
        `turn` (the chat's) has ended, with no StreamDone: the chat says that
        end."""
        ...
