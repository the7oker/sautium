#!/usr/bin/env python3
"""
The agent CLIs a release carries (docs/RELEASING.md "Each release"): which
version of Claude Code and of Codex it should pin, what the vendor changed on
the way there, and the bump itself.

    python scripts/agent_pins.py check [--json]
    python scripts/agent_pins.py notes <claude|codex> [--to <version>] [--out <file>]
    python scripts/agent_pins.py bump <claude|codex> <version> [--verify]

The pins are `backend/agents/<cli>/package.json`'s one dependency, installed by
its lockfile. Nothing here signs, tags, pushes or publishes.

`check` computes each CLI's candidate at the moment it runs:
  1. the package's plain releases, `X.Y.Z` among the registry document's
     versions — no pre-release, no Codex platform build (`0.172.0-linux-x64`
     is a version of `@openai/codex` itself);
  2. published at least a week ago;
  3. with a newer plain release after it;
  4. on a clean line: neither it nor any plain release above it deprecated or
     withdrawn (in the document's `time`, no longer in its `versions`). A
     deprecation or withdrawal above does not skip to an older one: the CLI is
     `held` with the vendor's message, for a person to read;
  5. no advisory against it, for the main package and each platform package
     (npm's bulk advisory endpoint, what `npm audit` asks) — one with an
     advisory is skipped;
  6. the newest such; for Claude Code also no newer than Anthropic's `stable`
     dist-tag;
  7. every platform package it names present, with an integrity and a
     registry signature, and the platforms the images and launchers install
     on all named — else `held`.
An advisory against the PIN is a hurry: the candidate is then the newest
release meeting 3-7 at or above the advisories' first patched version, two
days old instead of a week, and Claude Code's `stable` cap stands only where
`stable` is at or above that version (a week's wait for the tag defeats a
hurry; the design session's answer to Q12, 2026-12-02). The verdict: `current` (the pin is the
candidate), `routine` (a candidate above it), `hurry`, `held`; the exit code
0, or 2 for `hurry`, 3 for `held`.

`notes` writes the vendor's notes from the pin (exclusive) to the candidate
or --to (inclusive): Claude Code's CHANGELOG.md sections, Codex's GitHub
release bodies; each line marked with the lean-on keys it matches (LEAN_ON:
what the runners use, held to them by tests/test_agent_pins.py) and with
`security`; the range's advisories; the commit body's frame for the reading.

`bump` writes package.json's one dependency and regenerates the lockfile with
the npm of the Node.js the image pins (backend/Dockerfile.mac's NODE_VERSION
and NODE_SHA256_*), in a scratch folder: the npm `npm ci` will read the file
with, never a global one. --verify then fetches every tarball the lockfile
names, checks its sha512 against the lockfile's integrity and the registry's
ECDSA signature over `<name>@<version>:<integrity>` against npm's published
keys, and for Codex writes the release tag and the sha256 of its LICENSE and
NOTICE into backend/Dockerfile.mac's ARGs. The tree is written only after
all of it passed.
"""

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = "https://registry.npmjs.org"
GITHUB_API = "https://api.github.com"
GITHUB_RAW = "https://raw.githubusercontent.com"
USER_AGENT = "Sautium"
TIMEOUT = 60
DOCKERFILE = Path("backend") / "Dockerfile.mac"

WEEK = dt.timedelta(days=7)
HURRY_AGE = dt.timedelta(hours=48)
# What the images build for (linux x64 and arm64) and the launchers install on
REQUIRED_PLATFORMS = ("linux-x64", "linux-arm64", "darwin-arm64", "darwin-x64", "win32-x64")

PLAIN = re.compile(r"^\d+\.\d+\.\d+$")
PLATFORM_BUILD = re.compile(r"^(\d+\.\d+\.\d+)-(?:darwin|linux|win32)-(?:x64|arm64)$")


@dataclass(frozen=True)
class Cli:
    key: str
    name: str
    package: str
    folder: str
    cap_tag: Optional[str]


CLIS = {
    "claude": Cli("claude", "Claude Code", "@anthropic-ai/claude-code", "claude-code", "stable"),
    "codex": Cli("codex", "Codex", "@openai/codex", "codex", None),
}

# What the runners lean on, per CLI: each key a flag, `-c` key, environment
# variable or subcommand a spawn uses (tests/test_agent_pins.py fails on one
# a runner uses and this does not name), or a behaviour they depend on; each
# value the pattern that marks a line of the vendor's notes touching it.
LEAN_ON: Dict[str, Dict[str, str]] = {
    "claude": {
        "-p": r"(?<![\w-])-p\b|--print\b|\bheadless\b|non-interactive|print mode",
        "--tools": r"--tools\b",
        "--allowedTools": r"--allowed-?tools\b|\ballowedTools\b",
        "--permission-mode": r"--permission-mode|permission mode|\bdontAsk\b|permission prompt",
        "--strict-mcp-config": r"--strict-mcp-config|strict MCP",
        "--mcp-config": r"--mcp-config|\.mcp\.json|\bmcpServers\b",
        "--setting-sources": r"--setting-sources|setting sources|\bsettingSources\b",
        "--settings": r"--settings\b|settings\.json|managed settings",
        "disableAllHooks": r"\bdisableAllHooks\b|\bhooks?\b",
        "syncClaudeAiSkills": r"\bsyncClaudeAiSkills\b|claude\.ai skills?|\bsync(?:s|ed|ing)? .{0,40}\bskills?\b",
        "syncClaudeAiPlugins": r"\bsyncClaudeAiPlugins\b|claude\.ai plugins?|\bsync(?:s|ed|ing)? .{0,40}\bplugins?\b",
        "--system-prompt-file": r"--system-prompt-file|--system-prompt\b|system prompt",
        "--system-prompt-snapshot": r"--system-prompt-snapshot|prompt snapshot",
        "--output-format": r"--output-format|stream-json|output format|\bjson output",
        "--include-partial-messages": r"--include-partial-messages|partial messages",
        "--verbose": r"--verbose\b",
        "--resume": r"--resume\b|--continue\b|\bresum(?:e|ed|es|ing)\b",
        "--max-turns": r"--max-turns|max turns",
        "--model": r"--model\b",
        "result event": (r"\b(?:is_error|subtype|errors|api_error_status|session_id|startup_failure_reason"
                         r"|error_during_execution|error_max_turns)\b|result (?:event|message)"),
        "auth login": r"\bauth login\b|/login\b|\blog(?:ging)? ?in\b|\bOAuth\b|credentials",
        "auth status": r"\bauth status\b",
        "--json": r"--json\b",
        "CLAUDE_CONFIG_DIR": r"\bCLAUDE_CONFIG_DIR\b",
        "ENABLE_TOOL_SEARCH": r"\bENABLE_TOOL_SEARCH\b|tool search|\bToolSearch\b",
        "MAX_THINKING_TOKENS": r"\bMAX_THINKING_TOKENS\b|thinking tokens|thinking budget",
        "DISABLE_AUTOUPDATER": r"\bDISABLE_AUTOUPDATER\b|auto-?updat",
        "DISABLE_UPDATES": r"\bDISABLE_UPDATES\b|claude update\b",
        "CLAUDE_CODE_STARTUP_FAILURE_RESULTS": r"\bCLAUDE_CODE_STARTUP_FAILURE_RESULTS\b|startup failure",
        "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": (r"\bCLAUDE_CODE_DISABLE_ACCOUNT_DIALOG\b|--allow-account-switch"
                                               r"|another account"),
        "CLAUDE_CODE_MCP_STARTUP_WAIT_MS": r"\bCLAUDE_CODE_MCP_STARTUP_WAIT_MS\b|\bMCP_TIMEOUT\b",
        "HOME": r"\$HOME\b|home directory",
        "MCP client": r"\bMCP\b",
        "WebSearch / WebFetch": r"\bWebSearch\b|\bWebFetch\b|web search|web fetch",
        "mods": r"\bmods?\b",
        "autoMemoryEnabled": r"\bautoMemoryEnabled\b|auto[- ]?memory|MEMORY\.md",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": r"\bCLAUDE_CODE_DISABLE_AUTO_MEMORY\b|auto[- ]?memory",
        "minimum version": r"minimum version|\bminVersion\b|needs an update|too old|cli_version_too_old",
    },
    "codex": {
        "exec": r"\bexec\b",
        "exec resume": r"\bresum(?:e|ed|es|ing)\b",
        "--json": r"--json\b|\bJSONL?\b",
        "--ephemeral": r"\bephemeral\b",
        "--skip-git-repo-check": r"skip-git-repo-check|git repo check",
        "--ignore-user-config": r"--ignore-user-config|user config",
        "--ignore-rules": r"--ignore-rules|\brules? files?\b|exec ?policy|\bexecpolicy\b",
        "-m": r"(?<![\w-])-m\b|--model\b",
        "-c": r"(?<![\w-])-c\b|--config\b|config overrides?",
        "--disable": r"--disable\b|--enable\b|feature flags?|\[features\]",
        "--": r"(?<![\w-])--(?=\s|$)",
        "shell_tool": r"\bshell_tool\b|shell tool",
        "plugins": r"\bplugins?\b",
        "apps": r"\bapps\b|\bconnectors?\b",
        "multi_agent": r"\bmulti_agent\b|multi-agent|sub-?agents?",
        "tool_suggest": r"\btool_suggest\b|tool suggest",
        "goals": r"\bgoals?\b",
        "image_generation": r"\bimage_generation\b|image generation",
        "view_image": r"\bview_image\b|view image",
        "hooks": r"\bhooks?\b",
        "mcp_connection_sharing": (r"\bmcp_connection_sharing\b|connection sharing|shares MCP connections"
                                   r"|server/discover|2026-07-28"),
        "shell_snapshot": r"\bshell_snapshots?\b|shell snapshots?",
        "the turn's end": (r"turn's end|\bprocess groups?\b|child processes|\bshut(?:s|ting)? ?down\b"
                           r"|\bterminat(?:e|es|ed|ing|ion)\b"),
        "sandbox_mode": r"\bsandbox_mode\b|\bsandbox\b|read-only",
        "approval_policy": r"\bapproval_policy\b|\bapprovals?\b",
        "permission profiles": r"permission profiles?|permissions? profile|SandboxPolicy|sandbox polic",
        "model_reasoning_effort": r"reasoning[_ ]effort",
        "web_search": r"\bweb_search\b|web search",
        "agents.enabled": r"\bagents\.enabled\b|\[agents\]",
        "analytics.enabled": r"\banalytics\b|telemetry|\botel\b|\bmetrics\b",
        "check_for_update_on_startup": r"\bcheck_for_update\w*|update check",
        "model_instructions_file": r"\bmodel_instructions_file\b|instructions file|base instructions|AGENTS\.md",
        "project_doc_max_bytes": r"\bproject_doc\w*|project docs?\b|AGENTS(?:\.override)?\.md",
        "skills.include_instructions": r"\bskills\.include_instructions\b|\bskills?\b",
        "skills.bundled.enabled": r"\bskills\.bundled\b|bundled skills?|system skills?|\.system\b",
        "mcp_servers.*.command": r"\bmcp_servers\b|\bMCP\b",
        "mcp_servers.*.args": r"\bmcp_servers\b",
        "mcp_servers.*.env.*": r"\bmcp_servers\b.*\benv\b",
        "mcp_servers.*.env_vars": r"\benv_vars\b",
        "mcp_servers.*.startup_timeout_sec": r"\bstartup_timeout\w*|startup timeout",
        "mcp_servers.*.tool_timeout_sec": r"\btool_timeout\w*|tool timeout",
        "mcp_servers.*.default_tools_approval_mode": r"\bdefault_tools_approval_mode\b|tools? approval",
        "mcp_optional_startup_grace_ms": (r"\bmcp_optional_startup_grace_ms\b|startup grace|\blaz(?:y|ily)\b"
                                          r"|start on their first"),
        "features.code_mode.direct_only_tool_namespaces": r"\bdirect_only_tool_namespaces\b|code[_ -]mode",
        "events": (r"\bthread\.started\b|\bturn\.(?:completed|failed|started)\b|\bitem\.(?:started|updated|completed)\b"
                   r"|\berror events?\b|\bagent_message\b|\bmcp_tool_call\b|\bcommand_execution\b"),
        "login": r"\blogin\b|log ?in\b|sign[- ]?in\b|\bauth\.json\b|api key",
        "login status": r"\blogin status\b",
        "--with-api-key": r"--with-api-key",
        "--device-auth": r"--device-auth|device code|device auth",
        "CODEX_HOME": r"\bCODEX_HOME\b",
        "HOME": r"\$HOME\b|home directory",
        "DB_PASSWORD": r"\bDB_PASSWORD\b|\benv_vars\b",
        # The spawn setup both CLIs share shuts Claude Code's updater; Codex reads neither
        "DISABLE_AUTOUPDATER": r"\bDISABLE_AUTOUPDATER\b",
        "DISABLE_UPDATES": r"\bDISABLE_UPDATES\b",
    },
}
SECURITY = re.compile(r"secur|vulnerab|exfiltrat|sandbox escape|\bCVE-\d|\bGHSA-|injection", re.IGNORECASE)
_MARKERS = {cli: [(key, re.compile(pattern, re.IGNORECASE)) for key, pattern in keys.items()]
            for cli, keys in LEAN_ON.items()}


class Refused(SystemExit):
    def __init__(self, message: str):
        super().__init__(f"agent_pins: {message}")


# -- the network -----------------------------------------------------------------

def open_url(url: str, data: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None):
    request = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
    return urllib.request.urlopen(request, timeout=TIMEOUT)


def get_bytes(url: str, accept: Optional[str] = None) -> bytes:
    with open_url(url, headers={"Accept": accept} if accept else None) as response:
        return response.read()


def get_json(url: str, missing_ok: bool = False):
    """The document at `url`; None for a 404 when `missing_ok`."""
    try:
        return json.loads(get_bytes(url, "application/json"))
    except urllib.error.HTTPError as e:
        if missing_ok and e.code == 404:
            return None
        raise


def post_json(url: str, body) -> object:
    data = json.dumps(body).encode()
    with open_url(url, data, {"Content-Type": "application/json", "Accept": "application/json"}) as response:
        return json.loads(response.read())


def stream(url: str) -> Iterator[bytes]:
    with open_url(url) as response:
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                return
            yield chunk


def registry_document(package: str) -> dict:
    return get_json(f"{REGISTRY}/{package.replace('/', '%2F')}")


def registry_manifest(name: str, version: str) -> Optional[dict]:
    return get_json(f"{REGISTRY}/{name}/{version}", missing_ok=True)


def bulk_advisories(query: Dict[str, List[str]]) -> Dict[str, list]:
    return post_json(f"{REGISTRY}/-/npm/v1/security/advisories/bulk", query)


def github_advisory(ghsa: str) -> dict:
    return get_json(f"{GITHUB_API}/advisories/{ghsa}")


def github_advisories(package: str) -> list:
    query = urllib.parse.urlencode({"ecosystem": "npm", "affects": package, "per_page": 100})
    return get_json(f"{GITHUB_API}/advisories?{query}")


# -- versions ----------------------------------------------------------------------

def vkey(version: str) -> Tuple[int, int, int]:
    if not PLAIN.match(version):
        raise Refused(f"{version!r} is not a plain X.Y.Z version")
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


def plain_versions(doc: dict) -> List[str]:
    return sorted((v for v in doc["versions"] if PLAIN.match(v)), key=vkey)


def line_version(version: str) -> Optional[str]:
    """The plain release a version belongs to: itself, or a platform build's
    own; None for a pre-release."""
    if PLAIN.match(version):
        return version
    m = PLATFORM_BUILD.match(version)
    return m.group(1) if m else None


def published(doc: dict, version: str) -> dt.datetime:
    return dt.datetime.fromisoformat(doc["time"][version].replace("Z", "+00:00"))


def withdrawn(doc: dict) -> List[str]:
    return [v for v in doc["time"] if v not in ("created", "modified") and v not in doc["versions"]]


def line_issues(doc: dict, version: str) -> List[str]:
    """What clause 4 holds a version on: a deprecation or a withdrawal of it,
    of a release above it, or of a platform build of either."""
    at = vkey(version)
    issues = []
    for v, manifest in doc["versions"].items():
        line = line_version(v)
        if line and vkey(line) >= at and manifest.get("deprecated"):
            issues.append(f"{v} deprecated: {manifest['deprecated']}")
    for v in withdrawn(doc):
        line = line_version(v)
        if line and vkey(line) >= at:
            issues.append(f"{v} withdrawn (published {doc['time'][v]}, no longer in the registry)")
    return sorted(issues)


def platform_packages(doc: dict, cli: Cli, version: str) -> Dict[str, Tuple[str, str]]:
    """Platform → (package, version) of each platform build `version` names.
    Claude Code's are packages of their own; Codex's are npm aliases of its own
    platform versions (`npm:@openai/codex@0.172.0-linux-x64`)."""
    found = {}
    prefix = cli.package + "-"
    for alias, spec in (doc["versions"][version].get("optionalDependencies") or {}).items():
        if not alias.startswith(prefix):
            continue
        if spec.startswith("npm:"):
            name, _, real = spec[4:].rpartition("@")
        else:
            name, real = alias, spec
        found[alias[len(prefix):]] = (name, real)
    return found


# -- advisories -----------------------------------------------------------------------

def advisories_on(doc: dict, cli: Cli, version: str) -> List[dict]:
    """npm's advisories against `version` of the main package and each of its
    platform packages, one request."""
    query: Dict[str, List[str]] = {cli.package: [version]}
    if version in doc["versions"]:
        for name, real in platform_packages(doc, cli, version).values():
            query.setdefault(name, []).append(real)
    found = []
    for name, items in bulk_advisories(query).items():
        for item in items:
            found.append({"package": name, "id": item["url"].rsplit("/", 1)[-1], "url": item["url"],
                          "title": item["title"], "severity": item["severity"],
                          "vulnerable_versions": item["vulnerable_versions"]})
    return sorted(found, key=lambda a: (a["package"], a["id"]))


def first_patched(advisory: dict) -> Optional[str]:
    record = github_advisory(advisory["id"])
    for vulnerability in record.get("vulnerabilities") or []:
        if vulnerability["package"]["name"] == advisory["package"]:
            return vulnerability.get("first_patched_version")
    return None


def in_range(version: str, spec: str) -> Optional[bool]:
    """Whether GitHub's `vulnerable_version_range` (`>= 0.2.54, < 2.1.163`)
    covers `version`; None when the range does not read as plain versions."""
    at = vkey(version)
    for part in spec.split(","):
        m = re.fullmatch(r"\s*(<=|>=|<|>|=)\s*(\d+\.\d+\.\d+)\s*", part)
        if not m:
            return None
        op, bound = m.group(1), vkey(m.group(2))
        if not {"<": at < bound, "<=": at <= bound, ">": at > bound, ">=": at >= bound, "=": at == bound}[op]:
            return False
    return True


# -- the candidate ------------------------------------------------------------------

def read_pin(root: Path, cli: Cli) -> str:
    package = json.loads((root / "backend" / "agents" / cli.folder / "package.json").read_text())
    return package["dependencies"][cli.package]


def platforms_held(doc: dict, cli: Cli, version: str) -> List[str]:
    builds = platform_packages(doc, cli, version)
    held = [f"{version} names no {p} platform package" for p in REQUIRED_PLATFORMS if p not in builds]
    for plat, (name, real) in sorted(builds.items()):
        if name == cli.package:
            manifest = doc["versions"].get(real)
        else:
            manifest = registry_manifest(name, real)
        dist = (manifest or {}).get("dist") or {}
        if manifest is None:
            held.append(f"{plat}: {name}@{real} is not in the registry")
        elif not dist.get("integrity") or not dist.get("signatures"):
            held.append(f"{plat}: {name}@{real} has no integrity or no registry signature")
    return held


def assess(cli: Cli, pin: str, doc: dict, now: dt.datetime) -> dict:
    versions = plain_versions(doc)
    cap = doc["dist-tags"].get(cli.cap_tag) if cli.cap_tag else None
    held: List[str] = []
    if cli.cap_tag and cap is None:
        held.append(f"the registry has no `{cli.cap_tag}` dist-tag to cap the candidate at")
    if pin not in doc["versions"]:
        held.append(f"the pin {pin} is not in the registry's versions")

    on_pin = advisories_on(doc, cli, pin)
    floor = None
    if on_pin:
        patched = [first_patched(a) for a in on_pin]
        if None in patched:
            held.append("an advisory on the pin names no first patched version")
        else:
            floor = max(patched, key=vkey)
    min_age = HURRY_AGE if on_pin else WEEK
    lifted = bool(floor and cap and vkey(cap) < vkey(floor))
    capped = None if lifted else cap

    candidate, skipped, line_held = None, [], False
    for v in reversed(versions[:-1]):
        if vkey(v) < vkey(pin) or (floor and vkey(v) < vkey(floor)):
            break
        if (capped and vkey(v) > vkey(capped)) or now - published(doc, v) < min_age:
            continue
        issues = line_issues(doc, v)
        if issues:
            held.extend(issues)
            candidate, line_held = v, True
            break
        found = on_pin if v == pin else advisories_on(doc, cli, v)
        if found:
            skipped.append({"version": v, "advisories": found})
            continue
        candidate = v
        break
    if candidate and candidate != pin and not line_held:
        held.extend(platforms_held(doc, cli, candidate))
    if on_pin and candidate is None and floor:
        held.append(f"no release at or above {floor} meets the rule yet")

    if on_pin:
        verdict = "hurry"
    elif held:
        verdict = "held"
    elif candidate is None or candidate == pin:
        verdict = "current"
    else:
        verdict = "routine"
    newer = [v for v in versions if candidate and vkey(v) > vkey(candidate)]
    manifest = doc["versions"].get(candidate) if candidate else None
    attestations = ((manifest or {}).get("dist") or {}).get("attestations")
    return {
        "cli": cli.key,
        "name": cli.name,
        "package": cli.package,
        "verdict": verdict,
        "pin": pin,
        "pin_published": doc["time"].get(pin),
        "candidate": candidate,
        "candidate_published": doc["time"].get(candidate) if candidate else None,
        "newer": newer[0] if newer else None,
        "newest": versions[-1],
        "cap": {"tag": cli.cap_tag, "version": cap, "lifted": lifted} if cli.cap_tag else None,
        "between": [v for v in versions if candidate and vkey(pin) < vkey(v) <= vkey(candidate)],
        "deprecations": [{"version": v, "message": m["deprecated"]} for v, m in doc["versions"].items()
                         if m.get("deprecated") and line_version(v) and vkey(line_version(v)) > vkey(pin)],
        "withdrawals": [v for v in withdrawn(doc) if line_version(v) and vkey(line_version(v)) > vkey(pin)],
        "advisories": {"pin": on_pin, "candidate": None if line_held else []},
        "skipped": skipped,
        "hurry": {"first_patched": floor, "min_age_hours": 48} if on_pin else None,
        "held": held,
        "attestations": ({"url": attestations["url"],
                          "repository": ((manifest or {}).get("repository") or {}).get("url"),
                          "verified": False} if attestations else None),
    }


def check(root: Path, now: dt.datetime) -> dict:
    clis = {}
    for cli in CLIS.values():
        clis[cli.key] = assess(cli, read_pin(root, cli), registry_document(cli.package), now)
    return {"checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "clis": clis}


EXIT = {"current": 0, "routine": 0, "hurry": 2, "held": 3}


def exit_code(report: dict) -> int:
    return max(EXIT[c["verdict"]] for c in report["clis"].values())


def day(stamp: Optional[str]) -> str:
    return stamp[:10] if stamp else "?"


def advisory_words(found: List[dict]) -> str:
    return "; ".join(f"{a['id']} ({a['severity']}, {a['package']} {a['vulnerable_versions']}): {a['title']}"
                     for a in found) or "none"


def describe(c: dict) -> List[str]:
    cap = (f"; {c['cap']['tag']} {c['cap']['version']}"
           + (" (below the first patched: not the hurry's cap)" if c["cap"]["lifted"] else "")
           if c["cap"] else "")
    lines = [f"{c['name']} ({c['package']}): {c['verdict']}",
             f"  pin {c['pin']} ({day(c['pin_published'])}), newest {c['newest']}{cap}"]
    if c["candidate"]:
        newer = f", newer: {c['newer']}" if c["newer"] else ""
        lines.append(f"  candidate {c['candidate']} (published {day(c['candidate_published'])}{newer})")
        if c["between"]:
            lines.append(f"  between: {', '.join(c['between'])} ({len(c['between'])})")
    else:
        lines.append("  no candidate")
    lines.append(f"  advisories on the pin: {advisory_words(c['advisories']['pin'])}")
    if c["candidate"] and c["candidate"] != c["pin"]:
        on_candidate = c["advisories"]["candidate"]
        lines.append("  advisories on the candidate: "
                     + ("not asked (held)" if on_candidate is None else advisory_words(on_candidate)))
    if c["hurry"]:
        lines.append(f"  hurry: at least {c['hurry']['first_patched']}, two days old")
    for s in c["skipped"]:
        lines.append(f"  skipped {s['version']}: {advisory_words(s['advisories'])}")
    for reason in c["held"]:
        lines.append(f"  held: {reason}")
    if c["attestations"]:
        lines.append(f"  provenance: an attestation names {c['attestations']['repository']} (not verified)")
    return lines


# -- notes ------------------------------------------------------------------------------

def marks(cli: str, line: str) -> List[str]:
    found = [key for key, pattern in _MARKERS[cli] if pattern.search(line)]
    if SECURITY.search(line):
        found.insert(0, "security")
    return found


def marked(cli: str, text: str) -> Tuple[List[str], Dict[str, int]]:
    """`text` with each line that is not a heading prefixed by its marks, its
    headings one level below the version's own; the count of lines per mark."""
    out, counts = [], {}
    for line in text.splitlines():
        if line.startswith("#"):
            out.append("#" + line)
            continue
        found = marks(cli, line) if line.strip() else []
        for key in found:
            counts[key] = counts.get(key, 0) + 1
        out.append(f"[{', '.join(found)}] {line}" if found else line)
    return out, counts


def changelog_sections(text: str) -> Dict[str, str]:
    sections, current, lines = {}, None, []
    for line in text.splitlines():
        m = re.match(r"^## (\d+\.\d+\.\d+)\s*$", line)
        if m:
            if current:
                sections[current] = "\n".join(lines).strip("\n")
            current, lines = m.group(1), []
        elif current:
            lines.append(line)
    if current:
        sections[current] = "\n".join(lines).strip("\n")
    return sections


def claude_notes(versions: Sequence[str]) -> Tuple[str, Dict[str, Optional[str]]]:
    commit = get_bytes(f"{GITHUB_API}/repos/anthropics/claude-code/commits/main",
                       "application/vnd.github.sha").decode().strip()
    source = f"{GITHUB_RAW}/anthropics/claude-code/{commit}/CHANGELOG.md"
    sections = changelog_sections(get_bytes(source).decode("utf-8"))
    return source, {v: sections.get(v) for v in versions}


def codex_notes(versions: Sequence[str]) -> Tuple[str, Dict[str, Optional[str]]]:
    bodies = {}
    for v in versions:
        release = get_json(f"{GITHUB_API}/repos/openai/codex/releases/tags/rust-v{v}", missing_ok=True)
        bodies[v] = release["body"] if release else None
    return f"{GITHUB_API}/repos/openai/codex/releases/tags/rust-v<version>", bodies


def range_advisories(package: str, pin: str, to: str) -> List[str]:
    lines = []
    for record in github_advisories(package):
        if record.get("withdrawn_at"):
            continue
        for vulnerability in record.get("vulnerabilities") or []:
            if vulnerability["package"]["name"] != package:
                continue
            spec = vulnerability["vulnerable_version_range"] or ""
            covers = {v: in_range(v, spec) for v in (pin, to)}
            if not any(covers.values()) and None not in covers.values():
                continue
            said = ", ".join(f"covers {v}" if c else ("range unread" if c is None else f"not {v}")
                             for v, c in covers.items())
            lines.append(f"- {record['ghsa_id']} ({record['severity']}, {spec}, first patched "
                         f"{vulnerability.get('first_patched_version') or 'none'}; {said}): {record['summary']}")
    return lines


def notes(root: Path, cli: Cli, to: Optional[str], now: dt.datetime) -> str:
    doc = registry_document(cli.package)
    pin = read_pin(root, cli)
    report = assess(cli, pin, doc, now)
    to = to or report["candidate"]
    if to is None:
        raise Refused(f"{cli.name} has no candidate today: name the version with --to")
    if vkey(to) <= vkey(pin):
        raise Refused(f"--to {to} is not above the pin {pin}")
    if to not in doc["versions"]:
        raise Refused(f"{cli.package}@{to} is not in the registry")
    versions = [v for v in plain_versions(doc) if vkey(pin) < vkey(v) <= vkey(to)]
    source, bodies = (claude_notes if cli.key == "claude" else codex_notes)(versions)

    counts: Dict[str, int] = {}
    body_lines: List[str] = []
    for v in reversed(versions):
        body_lines += ["", f"## {v} (published {day(doc['time'][v])})", ""]
        if bodies[v] is None:
            body_lines.append(f"(no notes at {source.replace('<version>', v)})")
            continue
        lines, found = marked(cli.key, bodies[v])
        body_lines += lines
        for key, n in found.items():
            counts[key] = counts.get(key, 0) + n

    today = now.strftime("%Y-%m-%d")
    pick = report["candidate"] == to
    newer = f", newer: {report['newer']}" if pick and report["newer"] else ""
    cap = f" ({cli.cap_tag})" if pick and cli.cap_tag and report["cap"]["version"] == to else ""
    on_both = report["advisories"]["pin"] + ((report["advisories"]["candidate"] or []) if pick else [])
    advisories = "none on pin or candidate" if not on_both else advisory_words(on_both)
    chosen = (f"Candidate by scripts/agent_pins.py check ({today}): {cli.name} {to}{cap} "
              f"(published {day(doc['time'][to])[5:]}{newer})." if pick else
              f"{cli.name} {to} named by hand; the check's candidate ({today}): {report['candidate'] or 'none'}.")
    out = [
        f"# {cli.name} {pin} → {to}: the vendor's notes",
        "",
        f"Read {today} from {source}; plain versions only. A line's marks are the lean-on keys it matches",
        "(scripts/agent_pins.py LEAN_ON) and `security`. Verdict today: " + report["verdict"] + ".",
        "",
        "## The commit body (the reading fills the four classes)",
        "",
        "```",
        f"agents: {cli.name} {pin} → {to} (AGENT-BUMP {today})",
        "",
        chosen,
        f"Advisories: {advisories}.",
        "Security: <each line, its version, the surface, why it does or does not concern us>",
        "Lean-on: <each line, its version, the entry it touches, the test that proves it — new or named>",
        "Ordinary: <count>, e.g. <two or three>",
        "Not ours: <count>",
        "Rosters: <measured or unchanged>",
        "Lab: <the agent files on the tree's image, the planted-home checks>",
        "```",
        "",
        f"## Marks ({sum(counts.values())})",
        "",
    ]
    out += [f"- `{key}`: {n}" for key, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))] or ["- none"]
    out += ["", "## Advisories of the range (GitHub's database)", ""]
    out += range_advisories(cli.package, pin, to) or ["- none covers the pin or the target"]
    out += ["", f"## The notes, {len(versions)} versions"] + body_lines
    return "\n".join(out) + "\n"


# -- bump ---------------------------------------------------------------------------------

def dockerfile_args(text: str) -> Dict[str, str]:
    args = {}
    for m in re.finditer(r"^ARG ([A-Z0-9_]+)=(\S*)\s*$", text, re.MULTILINE):
        args.setdefault(m.group(1), m.group(2))
    return args


def set_dockerfile_args(text: str, values: Dict[str, str]) -> str:
    for name, value in values.items():
        text, n = re.subn(rf"^(ARG {name}=)\S*(\s*)$", lambda m: m.group(1) + value + m.group(2),
                          text, flags=re.MULTILINE)
        if n == 0:
            raise Refused(f"{DOCKERFILE} has no `ARG {name}=` line to write {value} into")
    return text


def host_node_arch() -> Tuple[str, str]:
    if sys.platform != "linux":
        raise Refused("bump runs the image's Linux Node.js: run it on Linux (WSL on Windows)")
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "x64", "AMD64"
    if machine in ("aarch64", "arm64"):
        return "arm64", "ARM64"
    raise Refused(f"the image pins no Node.js for {machine}")


def pinned_npm(root: Path, scratch: Path) -> List[str]:
    """The npm of the Node.js the image pins, unpacked into `scratch` after
    its sha256 matched the Dockerfile's."""
    args = dockerfile_args((root / DOCKERFILE).read_text())
    arch, suffix = host_node_arch()
    version, digest = args["NODE_VERSION"], args[f"NODE_SHA256_{suffix}"]
    name = f"node-v{version}-linux-{arch}"
    archive = scratch / f"{name}.tar.xz"
    sha = hashlib.sha256()
    with archive.open("wb") as f:
        for chunk in stream(f"https://nodejs.org/dist/v{version}/{name}.tar.xz"):
            sha.update(chunk)
            f.write(chunk)
    if sha.hexdigest() != digest:
        raise Refused(f"{name}.tar.xz has sha256 {sha.hexdigest()}, the image pins {digest}")
    with tarfile.open(archive, "r:xz") as tar:
        tar.extractall(scratch, filter="data")
    node = scratch / name
    return [str(node / "bin" / "node"), str(node / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js")]


def npm_env(scratch: Path, npm: List[str]) -> Dict[str, str]:
    """npm with no configuration of the person's: its own empty rc files and
    cache, the public registry."""
    for rc in ("npmrc", "npmrc-global"):
        (scratch / rc).touch()
    return {
        "PATH": os.pathsep.join([str(Path(npm[0]).parent), "/usr/bin", "/bin"]),
        "HOME": str(scratch),
        "npm_config_userconfig": str(scratch / "npmrc"),
        "npm_config_globalconfig": str(scratch / "npmrc-global"),
        "npm_config_cache": str(scratch / "npm-cache"),
        "npm_config_registry": REGISTRY + "/",
        "npm_config_update_notifier": "false",
    }


def lock_entries(lock: dict) -> List[Tuple[str, str, dict]]:
    """(name, version, entry) of every package the lockfile fetches."""
    entries = []
    for path, entry in lock["packages"].items():
        if path:
            entries.append((entry.get("name") or path.split("node_modules/")[-1], entry["version"], entry))
    return entries


def check_lock(lock: dict, cli: Cli, version: str) -> None:
    if lock["packages"][""].get("dependencies") != {cli.package: version}:
        raise Refused(f"the regenerated lockfile's root does not depend on {cli.package} {version} alone")
    if lock["packages"].get(f"node_modules/{cli.package}", {}).get("version") != version:
        raise Refused(f"the regenerated lockfile does not install {cli.package} {version}")
    for name, v, entry in lock_entries(lock):
        if not entry.get("resolved", "").startswith(REGISTRY + "/") or not entry.get("integrity"):
            raise Refused(f"{name}@{v} is not fetched from {REGISTRY} with an integrity")


def verify_signature(name: str, version: str, integrity: str, signatures: list, keys: Dict[str, dict],
                     published_at: Optional[dt.datetime] = None) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import load_der_public_key

    if not signatures:
        raise Refused(f"{name}@{version} carries no registry signature")
    message = f"{name}@{version}:{integrity}".encode()
    for signature in signatures:
        key = keys.get(signature["keyid"])
        if key is None:
            raise Refused(f"{name}@{version} is signed by {signature['keyid']}, not a key npm publishes")
        if key.get("expires"):
            expires = dt.datetime.fromisoformat(key["expires"].replace("Z", "+00:00"))
            if published_at is None or published_at >= expires:
                raise Refused(f"{name}@{version} is signed by {key['keyid']}, expired {key['expires']}")
        try:
            load_der_public_key(base64.b64decode(key["key"])).verify(
                base64.b64decode(signature["sig"]), message, ec.ECDSA(hashes.SHA256()))
        except InvalidSignature:
            raise Refused(f"{name}@{version}: the registry's signature does not verify") from None


def verify_lock(lock: dict) -> None:
    keys = {k["keyid"]: k for k in get_json(f"{REGISTRY}/-/npm/v1/keys")["keys"]}
    for name, version, entry in lock_entries(lock):
        manifest = registry_manifest(name, version)
        if manifest is None:
            raise Refused(f"{name}@{version} is not in the registry")
        dist = manifest["dist"]
        if dist["integrity"] != entry["integrity"] or dist["tarball"] != entry["resolved"]:
            raise Refused(f"{name}@{version}: the registry's tarball or integrity is not the lockfile's")
        published_at = None
        if any((keys.get(s["keyid"]) or {}).get("expires") for s in dist.get("signatures") or []):
            published_at = published(registry_document(name), version)
        verify_signature(name, version, entry["integrity"], dist.get("signatures") or [], keys, published_at)
        algorithm, _, expected = entry["integrity"].partition("-")
        if algorithm != "sha512":
            raise Refused(f"{name}@{version}: integrity {algorithm}, not sha512")
        sha = hashlib.sha512()
        size = 0
        for chunk in stream(entry["resolved"]):
            sha.update(chunk)
            size += len(chunk)
        if base64.b64encode(sha.digest()).decode() != expected:
            raise Refused(f"{name}@{version}: the tarball's sha512 is not the lockfile's integrity")
        provenance = " (an attestation, not verified)" if dist.get("attestations") else ""
        print(f"verified {name}@{version}: {size} bytes, sha512 and registry signature{provenance}")


def codex_license_args(version: str) -> Dict[str, str]:
    tag = f"rust-v{version}"
    values = {"CODEX_RELEASE_TAG": tag}
    for name in ("LICENSE", "NOTICE"):
        values[f"CODEX_{name}_SHA256"] = hashlib.sha256(get_bytes(f"{GITHUB_RAW}/openai/codex/{tag}/{name}")).hexdigest()
    return values


def bump(root: Path, cli: Cli, version: str, verify: bool, npm: Optional[List[str]] = None) -> None:
    vkey(version)
    folder = root / "backend" / "agents" / cli.folder
    package = json.loads((folder / "package.json").read_text())
    if list(package.get("dependencies") or {}) != [cli.package]:
        raise Refused(f"{folder / 'package.json'} must depend on {cli.package} alone")
    package["dependencies"][cli.package] = version
    lock_name = json.loads((folder / "package-lock.json").read_text())["name"]
    dockerfile = root / DOCKERFILE
    with tempfile.TemporaryDirectory(prefix="agent-pins-") as tmp:
        scratch = Path(tmp)
        work = scratch / "work" / lock_name
        work.mkdir(parents=True)
        package_text = json.dumps(package, indent=2) + "\n"
        (work / "package.json").write_text(package_text)
        npm = npm or pinned_npm(root, scratch)
        done = subprocess.run([*npm, "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"],
                              cwd=work, env=npm_env(scratch, npm), timeout=600)
        if done.returncode != 0:
            raise Refused(f"npm install --package-lock-only exited {done.returncode} (its words above); "
                          "the tree is as it was")
        lock_bytes = (work / "package-lock.json").read_bytes()
        lock = json.loads(lock_bytes)
        check_lock(lock, cli, version)
        docker_text = None
        if verify:
            if cli.key == "codex":
                docker_text = set_dockerfile_args(dockerfile.read_text(), codex_license_args(version))
            verify_lock(lock)
        (folder / "package.json").write_text(package_text)
        (folder / "package-lock.json").write_bytes(lock_bytes)
        if docker_text is not None:
            dockerfile.write_text(docker_text)
    print(f"{cli.name}: {folder / 'package.json'} and its lockfile now pin {version}"
          + (f"; {DOCKERFILE}'s Codex licence ARGs written" if docker_text is not None else ""))


def main() -> None:
    parser = argparse.ArgumentParser(description="The agent CLIs' pins: candidates, notes, bumps.")
    parser.add_argument("--repo", type=Path, default=ROOT)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check").add_argument("--json", action="store_true")
    p = sub.add_parser("notes")
    p.add_argument("cli", choices=sorted(CLIS))
    p.add_argument("--to")
    p.add_argument("--out", type=Path)
    p = sub.add_parser("bump")
    p.add_argument("cli", choices=sorted(CLIS))
    p.add_argument("version")
    p.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    root = args.repo.resolve()
    now = dt.datetime.now(dt.timezone.utc)
    if args.command == "check":
        report = check(root, now)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print("\n".join(line for c in report["clis"].values() for line in describe(c)))
        sys.exit(exit_code(report))
    if args.command == "notes":
        text = notes(root, CLIS[args.cli], args.to, now)
        if args.out:
            args.out.write_text(text)
        else:
            sys.stdout.write(text)
        return
    bump(root, CLIS[args.cli], args.version, args.verify)


if __name__ == "__main__":
    main()
