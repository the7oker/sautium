"""Gear research on a node nobody can research on, and an answer that cannot
be saved (ASSIST-1): the queue waits and says for what, one bad answer fails
its own model, and nothing half-written stays. A throwaway database; the
research calls are stand-ins, the Anthropic API tests/fake_model_api."""

import json
import re
import runpy
import sys
from pathlib import Path
from urllib.parse import urlparse

import pytest

psycopg2 = pytest.importorskip("psycopg2")

import claude_code                                                                # noqa: E402
import db_pool                                                                    # noqa: E402
import gear_research_worker as worker                                             # noqa: E402
from config import settings                                                       # noqa: E402
from routers import gear_models, profile                                          # noqa: E402

GOOD = {
    "new_attributes": [{"key": "impedance_probe", "label": "Impedance", "value_type": "number"}],
    "specs": [{"key": "impedance_probe", "value": "300", "raw_value": "300 ohm", "source_url": "https://example.org"}],
    "technologies": [{"key": "sennheiser.probe", "label": "Probe", "introduced_year": 1997}],
    "measured_caveats": [{"text": "Wants a volt.", "source_url": "https://example.org", "load_z_below": 50}],
    "sentiment": {"score": 8.7, "sample_size": 400, "praise": ["mids"], "criticism": ["bass"]},
    "research_summary": "A classic.",
}


@pytest.fixture
def gear(scratch_dsn, monkeypatch):
    """A node with no Claude Code and no key, its drain run by hand."""
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(settings, "anthropic_api_key", None)
    monkeypatch.setattr(claude_code, "get_claude_executable", lambda: None)
    monkeypatch.setattr(worker, "_worker_running", True)
    monkeypatch.setattr(worker, "PAUSE_BETWEEN_MODELS", 0)
    worker._drain_wake.clear()
    db_pool.close_pool()
    yield
    for table in ("gear_pair_notes", "user_gear", "gear_specs", "gear_model_technologies", "gear_measured_caveats",
                  "gear_sentiment_terms", "gear_models"):
        db_pool.db_execute(f"DELETE FROM {table}")
    db_pool.db_execute("DELETE FROM gear_technologies WHERE key = 'sennheiser.probe'")
    db_pool.db_execute("DELETE FROM gear_spec_attributes WHERE key = 'impedance_probe'")
    worker._drain_wake.clear()
    db_pool.close_pool()


def _add(model, category="headphones", status="own"):
    return profile.add_gear(profile.GearAddRequest(brand="Sennheiser", model=model, category=category, status=status))


def _state(table, row_id):
    return db_pool.db_query_one(f"SELECT research_state::text AS s FROM {table} WHERE id = %(i)s::uuid",
                                {"i": row_id})["s"]


def _answers(monkeypatch, by_model):
    """An assistant that can research, and what it answers for each model."""
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setattr(worker, "_run_research_call", lambda brand, model, category: by_model[model])


# -- nobody to ask -----------------------------------------------------------------

def test_gear_nobody_can_research_waits_and_says_for_what(gear, monkeypatch):
    """It was marked failed at once, "usually a transient timeout", with a
    Retry that could not work; and setting an assistant up later took none
    of it. Codex and an OpenAI key research no gear either."""
    monkeypatch.setattr(settings, "openai_api_key", "test-key", raising=False)
    added = _add("HD 600")
    worker._drain_queue()
    waits = {"for": "claude", "line": worker.NO_ASSISTANT_LINE}
    assert _state("gear_models", added["gear_model_id"]) == "queued"
    assert (added["research_state"], added["research_waits"]) == ("queued", waits)
    assert [r["research_waits"] for r in profile._load_gear_rows()] == [waits]
    assert gear_models.get_gear_model(added["gear_model_id"])["research_waits"] == waits
    assert not worker.waits_for_claude()           # the sign-in's notice is not this wait's


def test_the_queue_goes_on_when_an_assistant_is_set_up(gear, monkeypatch):
    from routers import settings as settings_router
    model_id = _add("HD 600")["gear_model_id"]
    worker._drain_queue()
    woke = []
    monkeypatch.setattr(gear_models, "wake_research_pages", lambda: woke.append(worker.held()))
    worker._drain_wake.clear()
    # a key that researches nothing wakes the pages alone
    monkeypatch.setattr(settings_router, "_read", lambda key: "openai")
    settings_router._apply_api_key_to_runtime("test-key")
    assert not worker._drain_wake.is_set() and woke[-1]["for"] == "claude"
    monkeypatch.setattr(settings_router, "_read", lambda key: "anthropic")
    settings_router._apply_api_key_to_runtime("test-key")
    assert worker._drain_wake.is_set() and woke[-1] is None
    _answers(monkeypatch, {"HD 600": GOOD})
    worker._drain_queue()
    assert _state("gear_models", model_id) == "cached"


@pytest.mark.parametrize("installing,present,wakes", [(True, False, False), (False, False, False), (False, True, True)])
def test_the_images_fetch_of_claude_code_wakes_the_queue_at_its_end(gear, monkeypatch, installing, present, wakes):
    from routers import settings as settings_router
    monkeypatch.setattr(settings_router.agent_install, "snapshot", lambda: {"installing": installing})
    monkeypatch.setattr(claude_code, "get_claude_executable", lambda: "claude" if present else None)
    settings_router._claude_fetch_moved()
    assert worker._drain_wake.is_set() is wakes


def test_the_assistants_tool_says_what_the_research_waits_for(gear, monkeypatch):
    """It said "started", ready in two minutes, on a node where nobody
    could begin it."""
    pytest.importorskip("mcp")
    import importlib.util
    path = Path(worker.__file__).resolve().parent.parent / "mcp" / "assistant_server.py"
    spec = importlib.util.spec_from_file_location("assistant_server_gear", path)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setattr(server, "_backend_post", lambda path, body: profile.add_gear(profile.GearAddRequest(**body)))
    tool = getattr(server.gear_add_candidate, "fn", server.gear_add_candidate)
    said = tool("Sennheiser", "HD 600", "headphones")
    assert worker.NO_ASSISTANT_LINE in said and "under way" not in said
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    assert "under way or next in line" in tool("Sennheiser", "HD 650", "headphones")
    monkeypatch.setattr(settings, "anthropic_api_key", None)
    monkeypatch.setattr(claude_code, "get_claude_executable", lambda: "claude")
    monkeypatch.setattr(claude_code.auth, "signed_in", lambda: False)
    said = tool("Sennheiser", "HD 650", "headphones")
    assert worker.SIGNED_OUT_LINE in said and "under way" not in said
    db_pool.db_execute("UPDATE gear_models SET research_state = 'cached' WHERE model = 'HD 650'")
    assert "researched already" in tool("Sennheiser", "HD 650", "headphones")
    db_pool.db_execute("UPDATE gear_models SET research_state = 'failed' WHERE model = 'HD 650'")
    assert "Retry" in tool("Sennheiser", "HD 650", "headphones")


def test_a_model_asked_for_by_hand_goes_back_to_the_queue_when_nobody_can_research_it(gear, monkeypatch):
    model = profile.add_gear(profile.GearAddRequest(brand="Sennheiser", model="HD 600", category="headphones",
                                                    status="want"))["gear_model_id"]
    monkeypatch.setattr("serving.hold_secrets", lambda: None)
    monkeypatch.setattr(sys, "argv", ["gear_research_worker.py", "--one", model])
    with pytest.raises(SystemExit, match="back in the queue"):
        runpy.run_path(worker.__file__, run_name="__main__")
    assert db_pool.db_query_one("SELECT research_state::text AS s FROM gear_models WHERE id = %(m)s::uuid",
                                {"m": model})["s"] == "queued"


# -- an answer that cannot be saved ------------------------------------------------

def _written(model_id):
    """What of an answer is in the database."""
    return db_pool.db_query_one("""
        SELECT (SELECT count(*) FROM gear_specs WHERE gear_model_id = %(m)s::uuid) AS specs,
               (SELECT count(*) FROM gear_model_technologies WHERE gear_model_id = %(m)s::uuid) AS technologies,
               (SELECT count(*) FROM gear_measured_caveats WHERE gear_model_id = %(m)s::uuid) AS caveats,
               (SELECT count(*) FROM gear_sentiment_terms WHERE gear_model_id = %(m)s::uuid) AS terms,
               (SELECT count(*) FROM gear_spec_attributes WHERE key = 'impedance_probe') AS attributes,
               sentiment_score::float AS score, sentiment_sample_size AS sample, research_summary AS summary
          FROM gear_models WHERE id = %(m)s::uuid""", {"m": model_id})


NOTHING = dict(specs=0, technologies=0, caveats=0, terms=0, attributes=0, score=None, sample=None, summary=None)


@pytest.mark.parametrize("bad", [
    {"specs": ["impedance 300"]},
    {"research_summary": ["a", "list"]},
    {"sentiment": "well liked"},
    {"sentiment": {"score": 8700, "sample_size": 4}},
    {"technologies": [{"key": "sennheiser.probe", "label": {"en": "Probe"}}]},
], ids=["spec-a-string", "summary-a-list", "sentiment-a-string", "score-out-of-range", "label-an-object"])
def test_an_answer_that_cannot_be_saved_fails_its_model_alone(gear, monkeypatch, bad):
    """It stayed "Researching…" with half of it written, and the queue
    stopped behind it, before a restart and after."""
    first, second = _add("HD 600")["gear_model_id"], _add("HD 650")["gear_model_id"]
    db_pool.db_execute("UPDATE gear_models SET created_at = now() - interval '1 hour' WHERE id = %(i)s::uuid",
                       {"i": first})
    _answers(monkeypatch, {"HD 600": {**GOOD, **bad}, "HD 650": {"research_summary": "Its brother."}})
    worker._drain_queue()
    assert (_state("gear_models", first), _state("gear_models", second)) == ("failed", "cached")
    assert _written(first) == NOTHING


def test_a_number_the_answer_words_is_left_out_and_the_rest_is_kept(gear, monkeypatch):
    worded = {**GOOD, "sentiment": {**GOOD["sentiment"], "score": "8.7/10", "sample_size": "~400"},
              "technologies": [{"key": "sennheiser.probe", "label": "Probe", "introduced_year": "late 1997"}]}
    a, b = _add("HD 600")["gear_model_id"], _add("HD 650")["gear_model_id"]
    _answers(monkeypatch, {"HD 600": worded, "HD 650": GOOD})
    worker._drain_queue()
    kept = dict(specs=1, technologies=1, caveats=1, terms=2, attributes=1, summary="A classic.")
    assert _written(a) == {**kept, "score": None, "sample": None}
    assert _written(b) == {**kept, "score": 8.7, "sample": 400}


def test_a_refresh_that_cannot_be_saved_keeps_what_was_known(gear, monkeypatch):
    model_id = _add("HD 600")["gear_model_id"]
    _answers(monkeypatch, {"HD 600": GOOD})
    worker._drain_queue()
    before = _written(model_id)
    gear_models.retry_research(model_id)
    _answers(monkeypatch, {"HD 600": {**GOOD, "research_summary": ["a", "list"]}})
    worker._drain_queue()
    assert _state("gear_models", model_id) == "failed" and _written(model_id) == before


def test_a_pairs_answer_that_cannot_be_saved_fails_the_pair_alone(gear, monkeypatch):
    amp, cans = _add("HDV 820", "amp")["gear_model_id"], _add("HD 800 S")["gear_model_id"]
    other = _add("HD 650")["gear_model_id"]
    worker.enqueue_pair(amp, cans)
    worker.enqueue_pair(amp, other)
    db_pool.db_execute("UPDATE gear_models SET research_state = 'cached'")
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setattr(worker, "_research", lambda system, user: (
        {"discussed": True, "summary": ["a", "list"]} if "800" in user
        else {"discussed": True, "summary": "Warm.", "sample_size": "a dozen", "terms": ["warm"]}))
    worker._drain_queue()
    rows = {(r["summary"], r["sample_size"], r["s"]) for r in db_pool.db_query(
        "SELECT summary, sample_size, research_state::text AS s FROM gear_pair_notes")}
    assert rows == {(None, None, "failed"), ("Warm.", None, "cached")}


def test_a_drain_that_crashed_leaves_its_claim_to_the_next_wake(gear, monkeypatch):
    """The database gone from under a call: the row was left researching
    until the backend's next start."""
    model_id = _add("HD 600")["gear_model_id"]
    calls = []

    def research(claimed):
        calls.append(_state("gear_models", claimed))
        if len(calls) == 1:
            worker.request_drain()                 # the Listener's, back on its connection
            raise psycopg2.OperationalError("server closed the connection")
        worker._worker_running = False
        return True
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setattr(worker, "research_one", research)
    worker._consumer_loop()
    assert calls == ["researching", "researching"] and _state("gear_models", model_id) == "researching"


# -- the Anthropic call ------------------------------------------------------------

def test_an_api_answer_that_is_not_whole_is_no_answer(gear, monkeypatch):
    pytest.importorskip("anthropic")
    from tests.fake_model_api import FakeModelApi
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    whole = json.dumps({"research_summary": "ok"})
    script = [{"text": whole, "stop": "max_tokens"}, {"text": whole, "stop": "refusal"},
              {"text": "Searching.", "stop": "pause_turn"}, {"text": whole}]
    with FakeModelApi(script) as api:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", api.url)
        assert [worker._call_anthropic_research("s", "u") for _ in range(3)] == [None, None, {"research_summary": "ok"}]
        assert {body["max_tokens"] for _, body in api.requests} == {worker.ANTHROPIC_MAX_TOKENS}


def test_the_page_promises_no_sync_of_gear():
    shell = (Path(worker.__file__).resolve().parent / "static" / "app-shell.js").read_text(encoding="utf-8")
    sheet = shell[shell.index("function paintGearDetail("):shell.index("function openGearRenameForm(")]
    assert not re.search(r"P2P|sync to everyone", sheet)
