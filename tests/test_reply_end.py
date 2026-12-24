"""How an assistant's reply ends (chat_messages.ended, ASSIST-1): what each
model API says of its stop, what the person reads of it now and after a
reload, and what goes back to the model with the next question. The model
APIs are tests/fake_model_api, the database a throwaway one."""

import json
import re
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("anthropic")
pytest.importorskip("openai")

from fastapi import FastAPI                                                       # noqa: E402
from fastapi.testclient import TestClient                                         # noqa: E402

import db_pool                                                                    # noqa: E402
import providers                                                                  # noqa: E402
import tools                                                                      # noqa: E402
import tools.executor                                                             # noqa: E402
from config import settings                                                       # noqa: E402
from providers import anthropic_provider, base, openai_compat, openai_provider    # noqa: E402
from providers.base import ReplyEnd, StreamDone, TextDelta                        # noqa: E402
from routers import chat                                                          # noqa: E402
from tests.fake_model_api import FakeModelApi                                     # noqa: E402

DELTA = (Path(__file__).resolve().parent.parent / "desktop" / "migrations" / "141_reply_end.sql").read_text(
    encoding="utf-8")
SAID = "Three albums of hers are here, and the first is the one to start with."
APIS = ("anthropic", "openai", "openai_compat")
LIMIT = {"anthropic": "max_tokens", "openai": "length", "openai_compat": "length"}
DECLINE = {"anthropic": "refusal", "openai": "content_filter", "openai_compat": "content_filter"}


@pytest.fixture
def db(scratch_dsn, monkeypatch):
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    db_pool.close_pool()
    yield
    db_pool.close_pool()


def _provider(name: str, api: FakeModelApi, monkeypatch):
    if name == "anthropic":
        monkeypatch.setenv("ANTHROPIC_BASE_URL", api.url)
        return anthropic_provider.AnthropicProvider(api_key="test-key")
    if name == "openai":
        return openai_provider.OpenAIProvider(api_key="test-key", base_url=f"{api.url}/v1")
    return openai_compat.OpenAICompatProvider(api_key="test-key", base_url=f"{api.url}/v1", model="local-model")


@pytest.fixture
def conversation(db, monkeypatch):
    """One chat. `ask(provider, question)` sends a question and waits for the
    turn's end; `events` are what its stream said, `kept` its rows."""
    session_id = db_pool.db_execute("INSERT INTO chat_sessions (title) VALUES (NULL) RETURNING id")["id"]
    published, over, titled = [], threading.Event(), []
    publish, left = chat._LiveRun.publish, chat._turn_ended
    monkeypatch.setattr(chat._LiveRun, "publish",
                        lambda run, sse: (published.append(sse), publish(run, sse))[1])
    monkeypatch.setattr(chat, "_turn_ended", lambda sid: (left(sid), over.set())[0])
    monkeypatch.setattr(chat, "_generate_session_title", lambda *a: titled.append(a[1]) and None)
    monkeypatch.setattr(chat, "signed_by", lambda request: None)      # the host's own key, no door here
    app = FastAPI()
    app.include_router(chat.router)
    client = TestClient(app)

    def ask(provider, question="What of hers do I have?"):
        name = provider.name
        monkeypatch.setattr(providers, "available_providers", lambda: [{"id": name, "name": name, "models": []}])
        monkeypatch.setattr(providers, "get_provider", lambda asked: provider if asked == name else None)
        published.clear()
        over.clear()
        r = client.post(f"/api/chat/sessions/{session_id}/messages", json={"message": question, "provider": name})
        assert r.status_code == 200, r.text
        assert over.wait(30)
        return r

    def said(event):
        return [json.loads(sse.split("data: ", 1)[1]) for sse in published if sse.startswith(f"event: {event}\n")]

    def kept():
        return [(r["content"], r["ended"]) for r in db_pool.db_query(
            "SELECT content, ended::text FROM chat_messages WHERE session_id = %(s)s AND role = 'assistant' "
            "ORDER BY id", {"s": session_id})]

    def reloaded():
        r = client.get(f"/api/chat/sessions/{session_id}/messages")
        return r.json()["messages"]
    return SimpleNamespace(id=session_id, ask=ask, said=said, kept=kept, reloaded=reloaded, titled=titled)


# -- the requests: what each API is asked with -------------------------------------

@pytest.mark.parametrize("name", APIS)
def test_a_request_bounds_the_answer_in_the_words_its_api_takes(conversation, monkeypatch, name):
    """OpenAI's models refuse `max_tokens`, and a tool call at any reasoning
    effort but none; a local server knows only the older parameter; and
    where the model thinks, the limit has room for the thinking too."""
    tools.ensure_definitions()
    with FakeModelApi([{"text": SAID}, {"text": "A title"}]) as api:
        provider = _provider(name, api, monkeypatch)
        conversation.ask(provider)
        assert provider.complete("a prompt", "a system prompt") == "A title"
        turn, one_shot = (body for _, body in api.requests)
    assert turn["tools"] and "tools" not in one_shot
    if name == "openai":
        for body in (turn, one_shot):
            assert body["max_completion_tokens"] >= 25000 and "max_tokens" not in body
        assert turn["reasoning_effort"] == "none" and "reasoning_effort" not in one_shot
    elif name == "openai_compat":
        for body in (turn, one_shot):
            assert body["max_tokens"] == 4096
            assert "max_completion_tokens" not in body and "reasoning_effort" not in body
    else:
        assert turn["max_tokens"] >= 32000 and one_shot["max_tokens"] >= 16000
    for body in (turn, one_shot):
        assert not {"temperature", "top_p", "top_k"} & set(body)


def test_the_thinking_goes_back_as_it_came_with_a_tools_answer(conversation, monkeypatch):
    monkeypatch.setattr(tools.executor, "execute_tool", lambda name, args: "{}")
    script = [{"thinking": "Look first.", "text": "Looking.", "tools": [{"tool": "search_tracks", "input": {"q": "x"}}]},
              {"text": " Found it."}]
    with FakeModelApi(script) as api:
        conversation.ask(_provider("anthropic", api, monkeypatch))
        _, second = (body for _, body in api.requests)
    asked, answered, result = second["messages"]
    assert answered == {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "Look first.", "signature": "sig_0"},
        {"type": "text", "text": "Looking."},
        {"type": "tool_use", "id": "toolu_0_0", "name": "search_tracks", "input": {"q": "x"}}]}
    assert result["content"][0]["tool_use_id"] == "toolu_0_0"
    assert conversation.kept() == [("Looking. Found it.", "whole")]


# -- the reply: said as what it is, now and after a reload -------------------------

@pytest.mark.parametrize("name", APIS)
@pytest.mark.parametrize("step,content,ended", [
    ("whole", SAID, "whole"),
    ("cut", f"{SAID}\n\n— {chat.CUT_REPLY}", "cut"),
    ("cut before a word", f"⚠️ {chat.CUT_BEFORE_A_WORD}", "empty"),
    ("declined", f"⚠️ {chat.DECLINED_REPLY}", "declined"),
    ("declined midway", f"{SAID}\n\n— {chat.DECLINED_MIDWAY}", "declined"),
    ("empty", f"⚠️ {chat.EMPTY_REPLY}", "empty"),
], ids=["whole", "cut", "cut-wordless", "declined", "declined-midway", "empty"])
def test_a_reply_is_said_as_what_it_is(conversation, monkeypatch, name, step, content, ended):
    """Before, a cut reply looked whole, and a declined or an empty one was
    an empty bubble, kept as a blank message the next request was refused
    for."""
    steps = {"whole": {"text": SAID}, "cut": {"text": SAID, "stop": LIMIT[name]},
             "cut before a word": {"stop": LIMIT[name]}, "declined": {"stop": DECLINE[name]},
             "declined midway": {"text": SAID, "stop": DECLINE[name]}, "empty": {}}
    with FakeModelApi([steps[step]]) as api:
        conversation.ask(_provider(name, api, monkeypatch))
    assert conversation.kept() == [(content, ended)]
    [done] = conversation.said("done")
    assert done["assistant_msg"]["content"] == content == conversation.reloaded()[-1]["content"]
    assert done.get("provider_error") == (None if ended == "whole" else re.split("— |⚠️ ", content)[-1])
    assert conversation.titled == ([SAID] if ended in ("whole", "cut") else [])


def test_a_tool_asked_for_in_a_cut_answer_does_not_run(conversation, monkeypatch):
    """Its arguments may be half of what the model meant."""
    monkeypatch.setattr(tools.executor, "execute_tool", lambda *a: pytest.fail("a cut tool call ran"))
    for name in ("anthropic", "openai"):
        with FakeModelApi([{"text": SAID, "tools": [{"tool": "play_all", "input": {}}], "stop": LIMIT[name]}]) as api:
            conversation.ask(_provider(name, api, monkeypatch))
            assert len(api.requests) == 1
    assert [ended for _, ended in conversation.kept()] == ["cut", "cut"]


def test_a_reply_cut_inside_its_list_shows_none_of_the_payload(conversation, monkeypatch):
    text = SAID + '\n\n[SAUTIUM_BLOCKS][{"kind":"tracks","items":[{"track_id":"8f0c'
    with FakeModelApi([{"text": text, "stop": "max_tokens"}]) as api:
        conversation.ask(_provider("anthropic", api, monkeypatch))
    assert conversation.kept() == [(f"{SAID}\n\n— {chat.CUT_REPLY}", "cut")]
    assert "SAUTIUM" not in "".join(d["text"] for d in conversation.said("delta"))


# -- the history: what goes back with the next question ----------------------------

@pytest.mark.parametrize("name", APIS)
def test_the_next_question_carries_what_counts_of_the_conversation(conversation, monkeypatch, name):
    """A cut reply goes back, which "go on" is asked about; an empty and a
    failed one do not, their questions do, in one turn with the next; a
    declined one takes its question along, or every question after it is
    declined too."""
    script = [{"text": "One."}, {"text": "Two.", "stop": LIMIT[name]}, {"stop": DECLINE[name]}, {}, {"text": "Five."}]
    with FakeModelApi(script) as api:
        provider = _provider(name, api, monkeypatch)
        for question in ("q1", "q2", "q3", "q4", "q5"):
            conversation.ask(provider, question)
        messages = [m for m in api.requests[-1][1]["messages"] if m["role"] != "system"]
    assert [ended for _, ended in conversation.kept()] == ["whole", "cut", "declined", "empty", "whole"]
    assert [(m["role"], m["content"]) for m in messages] == [
        ("user", "q1"), ("assistant", "One."), ("user", "q2"), ("assistant", f"Two.\n\n— {chat.CUT_REPLY}"),
        ("user", "q4\n\nq5")]


def test_the_history_is_the_last_ten_that_count_and_begins_with_a_question(db):
    sid = db_pool.db_execute("INSERT INTO chat_sessions (title) VALUES (NULL) RETURNING id")["id"]
    for i in range(8):
        db_pool.db_execute("INSERT INTO chat_messages (session_id, role, content) VALUES (%(s)s, 'user', %(c)s)",
                           {"s": sid, "c": f"q{i}"})
        db_pool.db_execute("INSERT INTO chat_messages (session_id, role, content, ended) "
                           "VALUES (%(s)s, 'assistant', %(c)s, %(e)s::reply_end)",
                           {"s": sid, "c": f"a{i}", "e": "empty" if i == 5 else "whole"})
    history = chat._history(sid, 2 ** 31 - 1)
    # the tenth back is a2, whose question is out of the window
    assert [m["content"] for m in history] == ["q3", "a3", "q4", "a4", "q5\n\nq6", "a6", "q7", "a7"]
    assert [m["role"] for m in history] == ["user", "assistant"] * 4
    # a list with no words is a whole reply with nothing an API would take
    db_pool.db_execute("UPDATE chat_messages SET content = '' WHERE session_id = %(s)s AND content = 'a7'", {"s": sid})
    assert [m["content"] for m in chat._history(sid, 2 ** 31 - 1)][-3:] == ["q5\n\nq6", "a6", "q7"]


# -- an error after the words ------------------------------------------------------

class _Scripted(base.BaseProvider):
    """A provider that says `events` and then raises `error`, if any."""
    name, display_name = "scripted", "Scripted"

    def __init__(self, *events, error=None):
        self.events, self.error = events, error

    def models(self):
        return ["m"]

    def complete(self, prompt, system_prompt, model=None, timeout=60):
        raise AssertionError("no one-shot call in a turn")

    def chat_stream(self, message, history=None, system_prompt="", model=None, turn=None):
        yield from self.events
        if self.error:
            raise self.error


BLOCKS = SAID + '\n\n[SAUTIUM_BLOCKS][{"kind":"hqp_ab","items":[{"filter":"poly-sinc-gauss-long"}]}][/SAUTIUM_BLOCKS]'
DONE = StreamDone(model="m", provider="scripted")


def test_an_error_on_the_providers_way_keeps_what_was_said(conversation):
    conversation.ask(_Scripted(TextDelta(SAID), error=RuntimeError("the pipe broke")))
    conversation.ask(_Scripted(error=RuntimeError("no pipe")))
    conversation.ask(_Scripted(TextDelta(SAID), StreamDone(model="m", provider="scripted", error="credit balance too low",
                                                          error_action={"label": "Top up", "url": "https://example.org"})))
    assert conversation.kept() == [
        (f"{SAID}\n\n— The assistant stopped on an error: the pipe broke", "cut"),
        ("⚠️ The assistant stopped on an error: no pipe", "failed"),
        (f"{SAID}\n\n— credit balance too low\n\n[Top up](https://example.org)", "cut")]
    assert conversation.titled == []


def test_a_list_that_cannot_be_looked_up_costs_the_list_alone(conversation, monkeypatch):
    """The lookup raised, and the reply the person had read was gone at the
    next load: no row was written."""
    def broken(raw):
        raise RuntimeError("the lookup failed")
    monkeypatch.setattr(chat, "_hydrate_blocks", broken)
    conversation.ask(_Scripted(TextDelta(BLOCKS), DONE))
    assert conversation.kept() == [(f"{SAID}\n\n— {chat.LIST_LOST}", "whole")]
    assert conversation.said("done")[0]["provider_error"] == chat.LIST_LOST and not conversation.said("error")


def test_a_list_the_database_refuses_leaves_the_words(conversation, monkeypatch):
    """A NUL in a name: JSONB holds none, and neither does text — one in the
    words themselves goes before they are shown."""
    monkeypatch.setattr(chat, "_hydrate_blocks", lambda raw: [{"kind": "hqp_ab", "items": [{"filter": "a\x00b"}]}])
    conversation.ask(_Scripted(TextDelta("A\x00" + BLOCKS), DONE))
    assert conversation.kept() == [(f"A{SAID}\n\n— {chat.LIST_LOST}", "whole")]


def test_an_emoji_that_came_in_two_halves_is_kept(conversation):
    """The database's text holds no half of one: the reply was not saved."""
    conversation.ask(_Scripted(TextDelta("Here \ud83d"), TextDelta("\ude00 and \ud83d"), DONE))
    assert conversation.kept() == [("Here \U0001f600 and \ufffd", "whole")] and not conversation.said("error")


@pytest.mark.parametrize("final,signed_out,ended", [
    (StreamDone(ended=ReplyEnd.CUT), False, "empty"), (StreamDone(error="overloaded"), False, "failed"),
    (StreamDone(), True, "failed"), (StreamDone(), False, "whole")])
def test_a_list_with_no_words_sends_no_words_of_the_nodes_back(final, signed_out, ended):
    """What a cut reply carries goes back as the model's: there it was only
    the node's own note."""
    assert chat._reply_as_kept("", True, final, signed_out).ended.value == ended


def test_a_reply_the_database_cannot_keep_says_so(conversation, monkeypatch):
    def away(*a, **kw):
        raise psycopg2.OperationalError("server closed the connection")
    monkeypatch.setattr(chat, "_keep_reply", away)
    conversation.ask(_Scripted(TextDelta(SAID), DONE))
    assert conversation.said("error") == [{"message": chat.NOT_SAVED}] and not conversation.said("done")


# -- the page: what is there to be copied ------------------------------------------

SHELL = (Path(chat.__file__).resolve().parents[1] / "static" / "app-shell.js").read_text(encoding="utf-8")
PAGE = """
const escapeHtml = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const outLink = url => url;
%s
console.log(JSON.stringify(%s.map(mdToHtml)));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_fenced_block_is_drawn_as_written():
    """The EQ text is given in one: its fence stood on the page among the
    words, to be copied with them."""
    eq = "iir:peak;f=100;g=-2;q=1,\niir:hshelf;f=8000;g=*1*;q=0.7"
    texts = [f"Paste it:\n```text\n{eq}\n```\nThen **listen**.", f"```\n{eq}", "```\n<b>\n\n| a |\n```", "a ```b``` c"]
    fns = "\n".join(SHELL[(at := SHELL.index(f"\n  function {f}(")):SHELL.index("\n  }\n", at) + 5]
                    for f in ("applyInlineMd", "mdToHtml"))
    done = subprocess.run(["node", "-e", PAGE % (fns, json.dumps(texts))], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [
        f"<p>Paste it:</p><pre><code>{eq}</code></pre><p>Then <strong>listen</strong>.</p>",
        f"<pre><code>{eq}</code></pre>",                      # still being written
        "<pre><code>&lt;b&gt;\n\n| a |</code></pre>", "<p>a ``<code>b</code>`` c</p>"]


# -- the one-shot calls: half an answer is no answer -------------------------------

@pytest.mark.parametrize("name", APIS)
def test_a_one_shot_answer_that_is_not_whole_is_refused(monkeypatch, name):
    """AI canon reads the answer as decisions: a cut list is not a shorter one."""
    script = [{"text": '[{"gid": "x"}', "stop": LIMIT[name]}, {"stop": DECLINE[name]}, {}, {"text": "[]"}]
    with FakeModelApi(script) as api:
        provider = _provider(name, api, monkeypatch)
        for _ in range(3):
            with pytest.raises(base.IncompleteReply):
                provider.complete("p", "s")
        assert provider.complete("p", "s") == "[]"


# -- delta 141: the replies kept before it -----------------------------------------

def test_the_delta_tells_the_ends_that_earlier_replies_tell_themselves(db):
    db_pool.db_execute("ALTER TABLE chat_messages DROP COLUMN ended")
    db_pool.db_execute("DROP TYPE reply_end")
    db_pool.db_execute("DELETE FROM chat_sessions")
    sid = db_pool.db_execute("INSERT INTO chat_sessions (title) VALUES (NULL) RETURNING id")["id"]
    out = chat.SIGNED_OUT_REPLY
    rows = [("user", "", None, "whole"), ("user", "⚠️ is that a warning?", None, "whole"),
            ("assistant", SAID, None, "whole"), ("assistant", "", None, "empty"), ("assistant", " \n", None, "empty"),
            ("assistant", "", [{"kind": "tracks"}], "whole"),
            ("assistant", "⚠️ Your credit balance is too low", None, "failed"),
            ("assistant", "⚠️ Your credit balance is too low\n\n[Top up balance](https://example.org/billing)", None,
             "failed"),
            ("assistant", "⚠️ Two of these are live takes.\n\nThe studio ones are on Diamond Life.", None, "whole"),
            ("assistant", "⚠️ One is a live take.", [{"kind": "tracks"}], "whole"),
            ("assistant", out, None, "failed"), ("assistant", f"{SAID}\n\n— {out}", None, "cut")]
    for role, content, blocks, _ in rows:
        db_pool.db_execute("INSERT INTO chat_messages (session_id, role, content, blocks_data) "
                           "VALUES (%(s)s, %(r)s::chat_role, %(c)s, %(b)s)",
                           {"s": sid, "r": role, "c": content, "b": json.dumps(blocks) if blocks else None})

    def ends():
        return [r["ended"] for r in db_pool.db_query("SELECT ended::text FROM chat_messages ORDER BY id")]
    db_pool.db_execute(DELTA)
    assert ends() == [ended for *_, ended in rows]
    # run again it tells nothing anew: a reply of today says its own end
    db_pool.db_execute("UPDATE chat_messages SET ended = 'whole'")
    db_pool.db_execute(DELTA)
    assert set(ends()) == {"whole"}


def test_the_enum_of_the_database_is_the_codes(db):
    rows = db_pool.db_query("SELECT unnest(enum_range(NULL::reply_end))::text AS v")
    assert [r["v"] for r in rows] == [e.value for e in ReplyEnd]
