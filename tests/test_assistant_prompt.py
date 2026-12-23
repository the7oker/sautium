"""What the assistant's instructions promise is what its road has
(ASSIST-1): the tools of that road alone, and no count of somebody's
library."""

import re
from pathlib import Path

import pytest

import assistant_prompt
import hqp_assistant
import tools

REPO = Path(__file__).resolve().parent.parent
MCP_TOOLS = set(re.findall(r"^@mcp\.tool\(.*\)\n(?:async )?def (\w+)\(",
                           (REPO / "mcp" / "assistant_server.py").read_text(encoding="utf-8"), re.M)
                ) | {t.name for t in hqp_assistant.TOOLS}


@pytest.fixture(scope="module")
def api_tools():
    from tools import REGISTRY
    tools.ensure_definitions()
    return set(REGISTRY.names())


def _named(prompt, known):
    return {w for w in re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", prompt) if w in known}


def _prompts(provider, monkeypatch, beyond):
    monkeypatch.setattr(assistant_prompt, "_describe_library_size", lambda: "~10 tracks")
    monkeypatch.setattr(assistant_prompt, "_describe_user_language", lambda: "")
    monkeypatch.setattr(assistant_prompt, "_describe_beyond_library", lambda: beyond)
    return assistant_prompt.get_system_prompt(provider)


BEYOND = [assistant_prompt._BEYOND_LIBRARY_ON, assistant_prompt._BEYOND_LIBRARY_OFF]


@pytest.mark.parametrize("beyond", BEYOND, ids=["beyond", "his-own"])
@pytest.mark.parametrize("provider", ["claude_code", "codex", "anthropic", "openai", "openai_compat"])
def test_a_prompt_names_only_the_tools_its_road_has(provider, beyond, api_tools, monkeypatch):
    has = MCP_TOOLS if provider in ("claude_code", "codex") else api_tools
    named = _named(_prompts(provider, monkeypatch, beyond), MCP_TOOLS | api_tools)
    assert named - has == set() and "generate_eq_preset" in named


def test_the_gear_rule_is_the_roads_own(monkeypatch):
    with_tools, without = (_prompts(p, monkeypatch, "") for p in ("claude_code", "anthropic"))
    assert "call gear_add_candidate for it" in with_tools
    assert "gear_" not in without and "never say that research of a model is running" in without
    assert "{gear}" not in with_tools + without


@pytest.mark.parametrize("provider", ["claude_code", "codex", "anthropic"])
@pytest.mark.parametrize("beyond", BEYOND, ids=["beyond", "his-own"])
def test_no_prompt_states_a_librarys_counts(provider, beyond, monkeypatch):
    prompt = _prompts(provider, monkeypatch, beyond).replace("~10 tracks", "")
    assert re.findall(r"~\d[\d.,]*k?\s*%|~\d[\d.,]*k?\s+(?:phantom )?(?:artists|albums|tracks) (?:detected|and|the)"
                      r"|\d+k artists|hundreds of (?:\\\s*)?thousands", prompt) == []


@pytest.mark.parametrize("provider", ["claude_code", "codex", "anthropic"])
def test_the_list_of_music_is_shown_as_the_page_reads_it(provider, monkeypatch):
    """Its braces stood doubled: a list written that way is not JSON."""
    prompt = _prompts(provider, monkeypatch, "")
    assert '{"kind": "artist", "items": [{"artist_id": "<uuid>"}, ...]}' in prompt
    assert "{{" not in prompt and "}}" not in prompt


# -- the EQ's text -----------------------------------------------------------------

def test_an_eq_comes_as_the_text_hqplayers_process_field_takes():
    """HQPlayer's manual, §7.3: the plugin's types and arguments, a
    comma-separated list, case-sensitive."""
    import json
    from eq_generator import eq_preset
    every = [{"type": "peak", "freq": 6500, "gain": -3, "q": 4}, {"type": "lowshelf", "freq": 100, "gain": 2.5},
             {"type": "HSC", "freq": 8500.5, "gain": -2, "slope": 0.7}, {"type": "high-pass", "freq": 20, "q": 0.5},
             {"type": "lp", "freq": 20000}, {"type": "notch", "freq": 50, "q": 10},
             {"type": "allpass", "freq": 90, "q": 1}, {"type": "band pass", "freq": 1000, "q": 2}]
    said = eq_preset("Warm bass", json.dumps(every), "warmer")
    text = next(line for line in said.splitlines() if line.startswith("iir:"))
    assert text.split(",") == [
        "iir:peak;f=6500;g=-3;q=4", "iir:lshelf;f=100;g=2.5;q=0.707", "iir:hshelf;f=8500.5;g=-2;s=0.7",
        "iir:hp;f=20;q=0.5", "iir:lp;f=20000;q=0.707", "iir:notch;f=50;q=10", "iir:ap;f=90;q=1", "iir:bp;f=1000;q=2"]
    assert "Process field" in said and "hqplayer_set_matrix_profile" in said
    assert not re.search(r"[Dd]ownload|/api/|\.txt|Browse|/var/", said)


@pytest.mark.parametrize("bad, says", [
    ("nonsense", "Expecting value"), ("[]", "non-empty"), ('{"type": "peak"}', "non-empty"),
    ('["peak"]', "filter 1 must have"), ('[{"type": "peak"}]', "filter 1 must have"),
    ('[{"type": "wah", "freq": 100}]', "unknown filter type 'wah'"),
    ('[{"type": "peak", "freq": "low"}]', "filter 1: freq, gain, q and slope are numbers"),
])
def test_filters_that_make_no_eq_are_said_to_the_assistant(bad, says, api_tools):
    from tools import REGISTRY
    answer = REGISTRY.get("generate_eq_preset").handler(name="x", filters_json=bad)
    assert answer.startswith("Error: ") and says in answer
