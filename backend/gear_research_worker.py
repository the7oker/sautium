"""
Gear research worker — Phase 2 of the gear catalog.

Picks up gear_models rows in research_state='queued', runs one AI
research call per model (Claude Code CLI with built-in WebSearch /
WebFetch preferred — subscription-billed, same runner the AI assistant and
ai_canon use; Anthropic API with the server-side web_search tool as
fallback), parses the strict-JSON payload defined by
gear_research_prompt.build_prompt() and persists it:

  - gear_specs               (+ AI-proposed gear_spec_attributes, seeded=FALSE)
  - gear_technologies        (+ gear_model_technologies links)
  - gear_sentiment_terms     (+ aggregate columns on gear_models)
  - research_summary / researched_at / research_state='cached'

Event-driven per project rules: routers/profile.py NOTIFYs
'gear_research' after inserting a queued row; the worker holds a
LISTEN connection (same pattern as the chat SSE listener) and drains
the whole queue on every wake-up. On startup it re-queues rows left
in 'researching' by a dead process, then drains any backlog — safe
because every write below is upsert-shaped (idempotent enrichment).

A model's answer is saved in one transaction with its state: all of it or
none. An answer that cannot be saved — a list where text belongs — fails its
own model, and the drain goes on to the next.

'failed' rows stay failed: research costs real tokens, so retries are
a deliberate user action (the Retry button), never an automatic loop.

Research runs on the Claude Code subscription. While its sign-in is lost
(claude_code.auth — the CLI's own verdict) the drain claims nothing
and a refused call puts its row back: the queue waits for the sign-in,
which wakes the drain (claude_code.auth.on_change). No timer re-tries
it, and nothing falls back to the pay-as-you-go key — a sign-in is the
owner's to restore, and the notices channel tells them (settings
`claude_code.signed_out`). The key is used where the owner chose it: a
node without the CLI, or one whose agent is the Anthropic API
(waits_for_claude). A node with neither the CLI nor a key has nobody to
ask (nobody_researches): its queue waits too, the gear pages say for what
(held), and the assistant's setting up wakes it (assistant_changed).

CLI (inside the backend container):
    python gear_research_worker.py --list
    python gear_research_worker.py --one <gear_model_id>
"""

import json
import logging
import math
import re
import threading
import time
from typing import Any, Dict, List, Optional

from psycopg2.extras import RealDictCursor

import claude_code
from config import settings
from db_pool import Listener, db_execute, db_query, db_query_one, transaction
from outside_text import web_address
from uuid_utils import (gear_caveat_uuid, gear_pair_uuid,
                        gear_spec_attribute_uuid, gear_technology_uuid)

logger = logging.getLogger(__name__)

# In-process drain signal. One long-lived consumer thread owns the drain;
# every producer just sets this Event. This deliberately replaces the old
# "kick a daemon thread that try-acquires a lock" scheme: try-acquire
# returned False mid-drain and dropped the wake-up on the floor, and the
# fallback leaned on in-process Postgres NOTIFY, which does NOT reliably
# reach this process's own LISTEN socket under Docker/WSL — together they
# stranded freshly-added models in 'queued' forever (observed live). With an
# Event the consumer clears-then-drains, so a set() that races an in-flight
# drain is never lost: the next wait() returns immediately and re-drains.
# NOTIFY + the LISTEN thread remain purely the cross-process wake path,
# folded into the same Event.
_drain_wake = threading.Event()


def request_drain() -> None:
    """Signal the consumer that the queue has work (any thread, non-blocking).

    Producers MUST commit their INSERT/UPDATE before calling this: the
    consumer clears the Event before it drains, so the row has to be visible
    by the time the woken drain runs its claim SELECT."""
    _drain_wake.set()


def _on_signin_change(signed_in: bool) -> None:
    if signed_in:
        request_drain()


claude_code.auth.on_change(_on_signin_change)


def assistant_changed() -> None:
    """An agent was installed or an API key set or taken away: what the queue
    waits for may be another thing now, or nothing. The gear pages read it
    again at once, the drain where it has someone to ask."""
    if not nobody_researches():
        request_drain()
    from routers.gear_models import wake_research_pages
    wake_research_pages()


RESEARCH_TIMEOUT_SECONDS = 600   # one model = many web fetches; chat's 150s is far too small.
                                 # 480 proved too tight for review-rich categories (Empyrean II
                                 # timed out on the first live drain) — headphones carry the
                                 # largest source corpus, so they set the budget.
RESEARCH_MODEL = "sonnet"        # Claude Code alias; measured-cheap and good enough for extraction
ANTHROPIC_RESEARCH_MODEL = "claude-sonnet-5"
ANTHROPIC_MAX_TURNS = 8          # pause_turn continuations for server-side web_search
ANTHROPIC_MAX_TOKENS = 16000     # the model's thinking counts in it, beside the JSON
PAUSE_BETWEEN_MODELS = 3         # seconds; politeness between research calls

_VALID_VALUE_TYPES = {"number", "string", "enum", "boolean"}

# CLI-level failures that time cures (an exhausted usage window, a rate
# limit, an overloaded or unreachable API, a CLI that died without a word)
# are infrastructure conditions, not verdicts about the model being
# researched: the row goes back to 'queued' and the drain pauses instead of
# burning the whole queue into 'failed' (observed live: an exhausted
# subscription window failed 10 models in under a minute). Read only off the
# CLI's own errors (`is_error`), never off the model's prose. A failure that
# belongs to the model (max turns spent, a prompt too long, the wallclock) is
# not one of these: requeued it would hold the head of the queue forever, so
# it ends 'failed' with its Retry. A lost sign-in is neither — no timer cures
# it (ResearchSignedOut).
_CLI_INFRA_RE = re.compile(
    r"limit reached|usage limit|rate.?limit|overloaded|API Error: (?:429|5\d\d)"
    r"|connection error|ECONN|ETIMEDOUT|ENOTFOUND|socket hang up|fetch failed"
    r"|^Claude Code error: unknown error",
    re.IGNORECASE,
)
INFRA_PAUSE_SECONDS = 15 * 60


class ResearchInfraPause(Exception):
    """AI backend temporarily unavailable — requeue and pause the drain."""


class ResearchSignedOut(Exception):
    """Claude Code refused the call, or there is nobody to ask — requeue; the
    queue waits for the sign-in, or for an assistant."""


# What a queued model waits for while Claude Code is signed out: the words of
# the device's card (static/app-shell.js)
SIGNED_OUT_LINE = ("Research runs on Claude Code, and Claude Code on this node is signed out. "
                   "Sign in again — the queue resumes on its own.")
# And on a node where nobody can research it
NO_ASSISTANT_LINE = ("Gear research runs on Claude Code or on an Anthropic API key, and this node has neither. "
                     "The research starts by itself once one is set up.")


_consumer_thread: Optional[threading.Thread] = None
_worker_running = False


# ─── AI call ────────────────────────────────────────────────────────────────

def _user_message(brand: str, model: str, category: str) -> str:
    return (
        f"Research this audio product now: {brand} {model} (category: {category}). "
        "Use web search to verify every value against real sources. "
        "RESEARCH BUDGET: at most ~8 web searches and ~10 page fetches total — "
        "take the first authoritative source per fact (manufacturer page beats "
        "aggregators), do not cross-check values that already have a solid source, "
        "and when the budget is spent STOP researching and emit the JSON with "
        "what you have. An incomplete-but-sourced payload beats a timeout. "
        "Return ONLY the JSON object described in the output schema — no prose "
        "before or after it."
    )


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not m:
        return None
    try:
        payload = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _api_chosen() -> bool:
    """The owner made the Anthropic API the node's agent and gave it a key:
    research may bill that key by the owner's own choice."""
    row = db_query_one("SELECT value FROM user_settings WHERE key = 'ai.provider'")
    return bool(row and row["value"] == "anthropic" and settings.anthropic_api_key)


def waits_for_claude(look: bool = True) -> bool:
    """Research waits for the Claude Code sign-in: the CLI is installed, it
    is signed out or its vendor refuses its version (the next release brings
    another), and the owner has not chosen the Anthropic API instead.
    The one rule for the drain's gate, a refused call and the notice;
    `look=False` reads the verdict as it stands and never asks the CLI
    (the notices are derived at every wake of a page)."""
    if claude_code.get_claude_executable() is None:
        return False
    if look:
        signed_in = claude_code.auth.signed_in()
    else:
        verdict = claude_code.auth.verdict()
        signed_in = verdict is None or verdict["signed_in"]
    refused = claude_code.auth.version_refused() is not None
    return (not signed_in or refused) and not _api_chosen()


def nobody_researches() -> bool:
    """This node has no road to a research call: no Claude Code program and
    no Anthropic key. Codex and an OpenAI key do not research gear."""
    return claude_code.get_claude_executable() is None and not settings.anthropic_api_key


def _call_claude_code_research(system_prompt: str, user_msg: str) -> Optional[Dict[str, Any]]:
    from claude_code_runner import RESEARCH, call_claude_code
    res = call_claude_code(
        message=user_msg,
        system_prompt=system_prompt,
        model=RESEARCH_MODEL,
        timeout_seconds=RESEARCH_TIMEOUT_SECONDS,
        tools=RESEARCH,
        max_turns=25,
    )
    answer = res.get("answer") or ""
    payload = None if res["is_error"] else _extract_json(answer)
    if payload is None:
        # Raised before the Anthropic fallback on purpose: when the
        # subscription window is exhausted or its sign-in lost, the
        # pay-as-you-go key is the wrong tool to silently burn instead.
        if waits_for_claude():
            raise ResearchSignedOut(claude_code.auth.verdict()["reason"] or "signed out")
        if res["is_error"] and _CLI_INFRA_RE.search(answer):
            raise ResearchInfraPause(answer[:120])
        logger.warning(f"gear research: Claude Code gave no JSON; head: {answer[:300]!r}")
    return payload


def _call_anthropic_research(system_prompt: str, user_msg: str) -> Optional[Dict[str, Any]]:
    if not settings.anthropic_api_key:
        return None                       # Claude Code answered without JSON, and there is no second road
    import anthropic
    from desktop import tls_trust
    client = anthropic.Anthropic(
        api_key=settings.anthropic_api_key, timeout=RESEARCH_TIMEOUT_SECONDS,
        http_client=anthropic.DefaultHttpxClient(verify=tls_trust.context()),
    )
    messages: List[Dict[str, Any]] = [{"role": "user", "content": user_msg}]
    response = None
    for _ in range(ANTHROPIC_MAX_TURNS):
        response = client.messages.create(
            model=ANTHROPIC_RESEARCH_MODEL,
            max_tokens=ANTHROPIC_MAX_TOKENS,
            system=system_prompt,
            messages=messages,
            tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 12}],
        )
        if response.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": response.content})
            continue
        break
    if response is None:
        return None
    if response.stop_reason != "end_turn":
        # Cut at its limit, declined, or still searching at the last turn: no whole answer
        logger.warning(f"gear research: the Anthropic API stopped for {response.stop_reason!r}")
        return None
    text = "".join(
        block.text for block in response.content if getattr(block, "type", "") == "text"
    )
    return _extract_json(text)


def _research(system_prompt: str, user_msg: str) -> Optional[Dict[str, Any]]:
    """One research call on the route the node allows: the Claude Code
    subscription while it is signed in, the Anthropic key when the CLI is
    absent or the owner chose the API (and as the fallback for an answer
    without JSON); signed out otherwise, the job waits for the sign-in, and
    with nobody to ask for an assistant."""
    if nobody_researches():
        raise ResearchSignedOut("no assistant here researches gear")
    if waits_for_claude():
        refused = claude_code.auth.version_refused()
        raise ResearchSignedOut(refused["words"] if refused
                                else claude_code.auth.verdict()["reason"] or "signed out")
    if claude_code.get_claude_executable() is not None and claude_code.auth.signed_in():
        payload = _call_claude_code_research(system_prompt, user_msg)
        if payload is not None:
            return payload
        logger.info("gear research: Claude Code path yielded no JSON, trying Anthropic API")
    return _call_anthropic_research(system_prompt, user_msg)


def _run_research_call(brand: str, model: str, category: str) -> Optional[Dict[str, Any]]:
    from gear_research_prompt import build_prompt
    return _research(build_prompt(brand, model, category),
                     _user_message(brand, model, category))


# ─── persistence ────────────────────────────────────────────────────────────
# Every write of one answer is on one cursor, its caller's transaction.

def _number(value: Any) -> Optional[float]:
    """A number the answer gives, or None for one it words ("~400", "late
    1997", "8.7/10"): the column takes a number, and none is guessed."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _resolve_attribute(cur, key: str, category: str,
                       proposed: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """Attribute id for `key`, creating an AI-proposed one (seeded=FALSE)
    when the payload carries its definition. Unknown key with no
    definition is skipped — the prompt demands reuse-or-propose, and
    silently minting half-defined attributes would rot the catalog."""
    cur.execute("SELECT id::text AS id FROM gear_spec_attributes WHERE key = %(k)s", {"k": key})
    row = cur.fetchone()
    if row:
        return row["id"]

    spec = proposed.get(key)
    if not spec:
        logger.warning(f"gear research: spec key {key!r} neither in catalog nor proposed — skipped")
        return None

    value_type = spec.get("value_type")
    if value_type not in _VALID_VALUE_TYPES:
        logger.warning(f"gear research: attribute {key!r} has invalid value_type {value_type!r} — skipped")
        return None
    applies_to = spec.get("applies_to") or [category]

    attr_id = str(gear_spec_attribute_uuid(key))
    cur.execute(
        """
        INSERT INTO gear_spec_attributes
            (id, key, label, description, unit, value_type, enum_values, applies_to, seeded)
        VALUES (%(id)s::uuid, %(key)s, %(label)s, %(descr)s, %(unit)s,
                %(vtype)s::spec_value_type, %(enum_values)s, %(applies)s, FALSE)
        ON CONFLICT (key) DO NOTHING
        """,
        {
            "id": attr_id,
            "key": key,
            "label": spec.get("label") or key,
            "descr": spec.get("description") or "",
            "unit": spec.get("unit"),
            "vtype": value_type,
            "enum_values": spec.get("enum_values"),
            "applies": applies_to,
        },
    )
    return attr_id


def _persist_specs(cur, model_id: str, category: str, payload: Dict[str, Any]) -> int:
    proposed = {
        a.get("key"): a for a in payload.get("new_attributes") or [] if a.get("key")
    }
    written = 0
    for spec in payload.get("specs") or []:
        key, value = spec.get("key"), spec.get("value")
        if not key or value is None:
            continue
        source_url = web_address(spec.get("source_url"))
        if not source_url:
            logger.warning(f"gear research: spec {key!r} names no web address as its source — skipped (unverifiable)")
            continue
        attr_id = _resolve_attribute(cur, key, category, proposed)
        if not attr_id:
            continue
        cur.execute(
            """
            INSERT INTO gear_specs (gear_model_id, attribute_id, value_text, raw_value, source_url)
            VALUES (%(m)s::uuid, %(a)s::uuid, %(v)s, %(raw)s, %(src)s)
            ON CONFLICT (gear_model_id, attribute_id)
            DO UPDATE SET value_text = EXCLUDED.value_text,
                          raw_value  = EXCLUDED.raw_value,
                          source_url = EXCLUDED.source_url
            """,
            {"m": model_id, "a": attr_id, "v": str(value),
             "raw": spec.get("raw_value"), "src": source_url},
        )
        written += 1
    return written


def _persist_technologies(cur, model_id: str, payload: Dict[str, Any]) -> int:
    written = 0
    for tech in payload.get("technologies") or []:
        key = tech.get("key")
        if not key:
            continue
        cur.execute("SELECT id::text AS id FROM gear_technologies WHERE key = %(k)s", {"k": key})
        row = cur.fetchone()
        if row:
            tech_id = row["id"]
        else:
            cur.execute(
                "SELECT id::text AS id FROM gear_brands WHERE LOWER(name) = LOWER(%(b)s)",
                {"b": tech.get("brand") or ""},
            )
            brand_row = cur.fetchone()
            tech_id = str(gear_technology_uuid(key))
            cur.execute(
                """
                INSERT INTO gear_technologies
                    (id, key, label, description, brand_id, patent_or_source,
                     introduced_year, applies_to, seeded)
                VALUES (%(id)s::uuid, %(key)s, %(label)s, %(descr)s, %(brand)s::uuid,
                        %(patent)s, %(year)s, %(applies)s, FALSE)
                ON CONFLICT (key) DO NOTHING
                """,
                {
                    "id": tech_id,
                    "key": key,
                    "label": tech.get("label") or key,
                    "descr": tech.get("description") or "",
                    "brand": brand_row["id"] if brand_row else None,
                    "patent": tech.get("patent_or_source"),
                    "year": _number(tech.get("introduced_year")),
                    "applies": tech.get("applies_to") or [],
                },
            )
        cur.execute(
            """
            INSERT INTO gear_model_technologies (gear_model_id, technology_id)
            VALUES (%(m)s::uuid, %(t)s::uuid)
            ON CONFLICT DO NOTHING
            """,
            {"m": model_id, "t": tech_id},
        )
        written += 1
    return written


_VALID_CAVEAT_ROLES = {"hp_out", "line_out", "transducer"}


def _persist_caveats(cur, model_id: str, payload: Dict[str, Any]) -> int:
    cur.execute(
        "DELETE FROM gear_measured_caveats WHERE gear_model_id = %(m)s::uuid",
        {"m": model_id},
    )
    written = 0
    for cv in payload.get("measured_caveats") or []:
        text = (cv.get("text") or "").strip()
        source_url = web_address(cv.get("source_url"))
        if not text or not source_url:
            continue  # measurement-tier claims are citation-mandatory
        role = cv.get("role")
        if role not in _VALID_CAVEAT_ROLES:
            role = None
        severity = cv.get("severity") if cv.get("severity") in ("info", "warn") else "warn"
        cur.execute(
            """
            INSERT INTO gear_measured_caveats
                (id, gear_model_id, role, severity, load_z_below, only_above_vrms, text, source_url)
            VALUES (%(id)s::uuid, %(m)s::uuid, %(role)s, %(sev)s::gear_caveat_severity,
                    %(lz)s, %(oav)s, %(t)s, %(src)s)
            ON CONFLICT (gear_model_id, text) DO UPDATE
            SET role = EXCLUDED.role, severity = EXCLUDED.severity,
                load_z_below = EXCLUDED.load_z_below,
                only_above_vrms = EXCLUDED.only_above_vrms,
                source_url = EXCLUDED.source_url
            """,
            {"id": str(gear_caveat_uuid(model_id, text)), "m": model_id,
             "role": role, "sev": severity, "lz": _number(cv.get("load_z_below")),
             "oav": _number(cv.get("only_above_vrms")), "t": text, "src": source_url},
        )
        written += 1
    return written


def _persist_sentiment(cur, model_id: str, payload: Dict[str, Any]) -> None:
    sentiment = payload.get("sentiment") or {}
    cur.execute(
        "DELETE FROM gear_sentiment_terms WHERE gear_model_id = %(m)s::uuid",
        {"m": model_id},
    )
    for polarity in ("praise", "criticism"):
        for term in sentiment.get(polarity) or []:
            term = str(term).strip()[:80]
            if not term:
                continue
            cur.execute(
                """
                INSERT INTO gear_sentiment_terms (gear_model_id, polarity, term)
                VALUES (%(m)s::uuid, %(p)s::gear_polarity, %(t)s)
                ON CONFLICT DO NOTHING
                """,
                {"m": model_id, "p": polarity, "t": term},
            )
    cur.execute(
        """
        UPDATE gear_models
        SET sentiment_score       = %(score)s,
            sentiment_sample_size = %(n)s,
            sentiment_updated_at  = now()
        WHERE id = %(m)s::uuid
        """,
        {"m": model_id, "score": _number(sentiment.get("score")),
         "n": _number(sentiment.get("sample_size"))},
    )


def _save_model(model_id: str, category: str, payload: Dict[str, Any]) -> str:
    """The whole of a model's answer and its state, or none of it. Returns
    what was written, for the log."""
    with transaction(RealDictCursor) as cur:
        n_specs = _persist_specs(cur, model_id, category, payload)
        n_techs = _persist_technologies(cur, model_id, payload)
        n_caveats = _persist_caveats(cur, model_id, payload)
        _persist_sentiment(cur, model_id, payload)
        cur.execute(
            """
            UPDATE gear_models
            SET research_state   = 'cached',
                research_summary = %(summary)s,
                researched_at    = now()
            WHERE id = %(m)s::uuid
            """,
            {"m": model_id, "summary": (payload.get("research_summary") or "").strip() or None},
        )
    return f"{n_specs} specs, {n_techs} technologies, {n_caveats} caveats"


def _fail_model(model_id: str, name: str, why: str) -> bool:
    db_execute(
        "UPDATE gear_models SET research_state = 'failed' WHERE id = %(m)s::uuid",
        {"m": model_id},
    )
    _notify_state(model_id, "failed")
    logger.error(f"gear research: FAILED {name} ({why})")
    return False


def research_one(model_id: str) -> bool:
    """Full research cycle for one gear model. Returns True on success.
    Caller must have already claimed the row (research_state='researching')."""
    head = db_query_one(
        """
        SELECT gm.model, gm.category::text AS category, b.name AS brand
        FROM gear_models gm JOIN gear_brands b ON b.id = gm.brand_id
        WHERE gm.id = %(id)s::uuid
        """,
        {"id": model_id},
    )
    if not head:
        logger.error(f"gear research: model {model_id} vanished")
        return False

    brand, model, category = head["brand"], head["model"], head["category"]
    logger.info(f"gear research: start {brand} {model} ({category})")
    started = time.time()

    try:
        payload = _run_research_call(brand, model, category)
    except (ResearchInfraPause, ResearchSignedOut):
        raise
    except Exception as e:
        logger.error(f"gear research: call failed for {brand} {model}: {e}")
        payload = None

    if not payload:
        return _fail_model(model_id, f"{brand} {model}", "no parseable payload")
    try:
        written = _save_model(model_id, category, payload)
    except Exception as e:
        return _fail_model(model_id, f"{brand} {model}", f"its answer could not be saved: {e!r}")
    _notify_state(model_id, "cached")
    logger.info(f"gear research: done {brand} {model} — {written}, {time.time() - started:.0f}s")
    return True


# ─── pair-synergy research ──────────────────────────────────────────────────

def enqueue_pair(model_a: str, model_b: str) -> None:
    """Queue a pair-synergy research job (idempotent) and wake the worker."""
    a, b = sorted((model_a, model_b))
    db_execute(
        """
        INSERT INTO gear_pair_notes (id, model_a, model_b)
        VALUES (%(id)s::uuid, %(a)s::uuid, %(b)s::uuid)
        ON CONFLICT (model_a, model_b) DO NOTHING
        """,
        {"id": str(gear_pair_uuid(a, b)), "a": a, "b": b},
    )
    db_execute("SELECT pg_notify('gear_research', %(p)s)", {"p": f"pair:{a}:{b}"})
    request_drain()


def _pair_names(pair_id: str) -> Optional[Dict[str, str]]:
    return db_query_one(
        """
        SELECT pn.id::text AS id,
               ba.name || ' ' || ga.model AS name_a,
               bb.name || ' ' || gb.model AS name_b
        FROM gear_pair_notes pn
        JOIN gear_models ga ON ga.id = pn.model_a
        JOIN gear_brands ba ON ba.id = ga.brand_id
        JOIN gear_models gb ON gb.id = pn.model_b
        JOIN gear_brands bb ON bb.id = gb.brand_id
        WHERE pn.id = %(id)s::uuid
        """,
        {"id": pair_id},
    )


def research_pair(pair_id: str) -> bool:
    from gear_research_prompt import build_pair_prompt
    head = _pair_names(pair_id)
    if not head:
        return False
    logger.info(f"gear research: pair start {head['name_a']} + {head['name_b']}")
    started = time.time()
    system_prompt = build_pair_prompt(head["name_a"], head["name_b"])
    user_msg = (
        f"Research this pairing now: {head['name_a']} + {head['name_b']}. "
        "RESEARCH BUDGET: at most ~6 web searches / ~8 page fetches; when spent, "
        "emit the JSON with what you have (discussed:false is a valid answer). "
        "Return ONLY the JSON object."
    )
    try:
        payload = _research(system_prompt, user_msg)
    except (ResearchInfraPause, ResearchSignedOut):
        raise
    except Exception as e:
        logger.error(f"gear research: pair call failed: {e}")
        payload = None

    name = f"{head['name_a']} + {head['name_b']}"
    if payload is None:
        return _fail_pair(pair_id, name, "no parseable payload")
    discussed = bool(payload.get("discussed"))
    try:
        db_execute(
            """
            UPDATE gear_pair_notes
            SET research_state = 'cached',
                summary     = %(summary)s,
                terms       = %(terms)s,
                sample_size = %(n)s,
                source_urls = %(srcs)s,
                researched_at = now()
            WHERE id = %(id)s::uuid
            """,
            {
                "id": pair_id,
                "summary": (payload.get("summary") or "").strip() or None if discussed else None,
                "terms": [str(t)[:80] for t in (payload.get("terms") or [])][:6] if discussed else None,
                "n": _number(payload.get("sample_size")) if discussed else None,
                "srcs": [u for u in map(web_address, payload.get("source_urls") or []) if u][:6] if discussed else None,
            },
        )
    except Exception as e:
        return _fail_pair(pair_id, name, f"its answer could not be saved: {e!r}")
    db_execute("SELECT pg_notify('sautium_gear_state', %(p)s)", {"p": f"pair:{pair_id}:cached"})
    logger.info(
        f"gear research: pair done {name} — "
        f"{'discussed' if discussed else 'not discussed'}, {time.time() - started:.0f}s"
    )
    return True


def _fail_pair(pair_id: str, name: str, why: str) -> bool:
    db_execute(
        "UPDATE gear_pair_notes SET research_state = 'failed' WHERE id = %(id)s::uuid",
        {"id": pair_id},
    )
    logger.error(f"gear research: pair FAILED {name} ({why})")
    return False


def _claim_next_pair() -> Optional[str]:
    row = db_execute(
        """
        UPDATE gear_pair_notes
        SET research_state = 'researching'
        WHERE id = (
            SELECT id FROM gear_pair_notes
            WHERE research_state = 'queued'
            ORDER BY created_at
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        RETURNING id::text AS id
        """
    )
    return row["id"] if row else None


# ─── queue ──────────────────────────────────────────────────────────────────

def _notify_state(model_id: str, state: str) -> None:
    """Wake UI chips over the gear-state SSE bridge."""
    db_execute("SELECT pg_notify('sautium_gear_state', %(p)s)",
               {"p": f"{model_id}:{state}"})


def _claim_next() -> Optional[str]:
    row = db_execute(
        """
        UPDATE gear_models
        SET research_state = 'researching'
        WHERE id = (
            SELECT id FROM gear_models
            WHERE research_state = 'queued'
            ORDER BY created_at
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        RETURNING id::text AS id
        """
    )
    if row:
        _notify_state(row["id"], "researching")
    return row["id"] if row else None


def _requeue(model_id: Optional[str], pair_id: Optional[str]) -> None:
    """Put a claimed job back: the call never got to research it."""
    if model_id:
        db_execute(
            "UPDATE gear_models SET research_state = 'queued' WHERE id = %(m)s::uuid",
            {"m": model_id},
        )
        _notify_state(model_id, "queued")
    else:
        db_execute(
            "UPDATE gear_pair_notes SET research_state = 'queued' WHERE id = %(m)s::uuid",
            {"m": pair_id},
        )


def _park() -> None:
    """The queue waits for the Claude Code sign-in (waits_for_claude), or for
    an assistant that researches at all (nobody_researches), and claims
    nothing more — either wakes the drain again (_on_signin_change,
    assistant_changed). Queued work waiting on the sign-in is a notice
    (settings `claude_code.signed_out`), so the notices channel hears every
    time the queue parks with work in it; the gear pages say the other
    (held)."""
    row = db_query_one(
        """
        SELECT EXISTS (SELECT 1 FROM gear_models WHERE research_state = 'queued')
            OR EXISTS (SELECT 1 FROM gear_pair_notes WHERE research_state = 'queued')
               AS waiting
        """
    )
    if row["waiting"]:
        logger.info("gear research: the queue waits for %s", "an assistant that researches gear"
                    if nobody_researches() else "the Claude Code sign-in")
        db_execute("NOTIFY sautium_notices")


_held: Optional[Dict[str, str]] = None


def held() -> Optional[Dict[str, str]]:
    """Why the drain waits before its next claim, or None: `for`, what it
    waits for ("claude" | "music" | "quiet") — what the gear chip has room
    for — and `line`, that in words: nobody here can research
    (nobody_researches), whatever plays or is quiet, or the hold's own (the
    music's, or the quiet hours' with their end). A model still queued says
    it in place of "Awaiting research" (B-296)."""
    if nobody_researches():
        return {"for": "claude", "line": NO_ASSISTANT_LINE}
    return _held


def waits_now() -> Optional[Dict[str, str]]:
    """What a model queued now waits for, all told: held's, or the Claude
    Code sign-in, which the gear pages say by its notice
    (`claude_code.signed_out`) and an answer in words must say itself."""
    if waits_for_claude():
        refused = claude_code.auth.version_refused()
        return {"for": "signin", "line": refused["words"] if refused else SIGNED_OUT_LINE}
    return held()


def _said(line: Optional[str]) -> None:
    """The drain's hold began, changed its reason or ended: the gear pages
    hear it as they hear a row's transition."""
    global _held
    from desktop.p2p import load_meter
    from routers.gear_models import wake_research_pages
    _held = None if line is None else {
        "for": "music" if line == load_meter.LISTENING_WAIT else "quiet", "line": line}
    wake_research_pages()


def _drain_queue() -> None:
    # Models first (they feed specs/sentiment), then pair-synergy jobs.
    from desktop.p2p import load_meter
    while _worker_running:
        # Before the claim: held while HQPlayer plays here or the quiet hours
        # are on (LISTEN-YIELD-1, QUIET-PI-1)
        load_meter.listening.hold(stop=lambda: not _worker_running, quiet=True, on_line=_said,
                                  on_wait=lambda held: None if held else _said(None))
        if not _worker_running:
            return
        if nobody_researches() or waits_for_claude():
            _park()
            return
        model_id = _claim_next()
        pair_id = None
        if not model_id:
            pair_id = _claim_next_pair()
            if not pair_id:
                return
        try:
            if model_id:
                research_one(model_id)
            else:
                research_pair(pair_id)
        except ResearchSignedOut as e:
            _requeue(model_id, pair_id)
            logger.warning(f"gear research: the call was refused ({e})")
            _park()
            return
        except ResearchInfraPause as e:
            _requeue(model_id, pair_id)
            logger.warning(
                f"gear research: AI backend unavailable ({e}); pausing drain "
                f"for {INFRA_PAUSE_SECONDS // 60} min"
            )
            slept = 0
            while _worker_running and slept < INFRA_PAUSE_SECONDS:
                time.sleep(30)
                slept += 30
            continue
        time.sleep(PAUSE_BETWEEN_MODELS)


def _requeue_orphans() -> None:
    """Rows stuck in 'researching' mean a process, or a drain of this one,
    died with them claimed — the claim is the one consumer's, so before its
    next drain they go back to the queue."""
    n = db_query(
        """
        UPDATE gear_models SET research_state = 'queued'
        WHERE research_state = 'researching'
        RETURNING id
        """
    )
    n2 = db_query(
        """
        UPDATE gear_pair_notes SET research_state = 'queued'
        WHERE research_state = 'researching'
        RETURNING id
        """
    )
    if n or n2:
        logger.info(f"gear research: re-queued {len(n)} model + {len(n2)} pair orphan(s)")


def _consumer_loop() -> None:
    """Own the queue drain. Block on the wake Event until a producer (or the
    LISTEN thread) signals work, then drain to empty. clear() precedes the
    drain so a set() racing an in-flight drain survives for the next pass —
    the row is already committed, so the worst case is one harmless empty
    re-drain, never a lost wake-up. A drain that crashed (the database gone
    from under it) leaves its claim to the next one, as a dead process does."""
    orphans = True
    _drain_wake.set()  # sweep anything already queued at startup
    while _worker_running:
        _drain_wake.wait()
        if not _worker_running:
            break
        _drain_wake.clear()
        try:
            if orphans:
                _requeue_orphans()
                orphans = False
            _drain_queue()
        except Exception:
            orphans = True
            logger.exception("gear research: drain crashed; will re-drain on next wake")


# Bridges cross-process NOTIFY into the wake Event. In-process
# producers set the Event directly via request_drain(); this listener exists
# so a NOTIFY fired from another process still wakes the consumer. Every
# (re)connect re-sweeps: anything queued while the socket was down would
# otherwise wait for the next producer.
_listener = Listener("gear-research-listener", ("gear_research",),
                     on_notify=lambda notifies: _drain_wake.set(), on_connect=_drain_wake.set)


def start_gear_research_worker() -> None:
    global _consumer_thread, _worker_running
    if _consumer_thread and _consumer_thread.is_alive():
        return
    _worker_running = True
    _consumer_thread = threading.Thread(
        target=_consumer_loop, daemon=True, name="gear-research-worker"
    )
    _consumer_thread.start()
    _listener.start()
    logger.info("gear research worker started")


def stop_gear_research_worker() -> None:
    global _worker_running
    _worker_running = False
    _drain_wake.set()  # unblock the consumer's wait() so it can observe the flag
    from desktop.p2p import load_meter
    load_meter.listening.interrupt()
    if _consumer_thread:
        _consumer_thread.join(timeout=3)
    _listener.stop()


# ─── CLI ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    from serving import hold_secrets
    hold_secrets()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Gear research worker CLI")
    parser.add_argument("--list", action="store_true", help="show queue state")
    parser.add_argument("--one", metavar="MODEL_ID", help="research a single gear_models id")
    args = parser.parse_args()

    if args.list:
        for r in db_query(
            """
            SELECT gm.id::text AS id, b.name AS brand, gm.model,
                   gm.category::text AS category, gm.research_state::text AS state
            FROM gear_models gm JOIN gear_brands b ON b.id = gm.brand_id
            ORDER BY gm.research_state, b.name, gm.model
            """
        ):
            print(f"{r['state']:12s} {r['id']}  {r['brand']} {r['model']} ({r['category']})")
    elif args.one:
        _worker_running = True
        db_execute(
            "UPDATE gear_models SET research_state = 'researching' WHERE id = %(m)s::uuid",
            {"m": args.one},
        )
        try:
            ok = research_one(args.one)
        except (ResearchInfraPause, ResearchSignedOut) as e:
            _requeue(args.one, None)
            raise SystemExit(f"Not researched, and back in the queue: {e}")
        raise SystemExit(0 if ok else 1)
    else:
        parser.print_help()
