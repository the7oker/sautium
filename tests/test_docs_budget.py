"""CLAUDE.md is loaded into every agent session and every subagent, and is
carried in every turn after that, so each byte of it is paid on every turn of
every agent (DOCS-AUDIT-1 measured 9.7 % of all agent context in one week at
108 KB). It holds the rules and the pointers; a slice's dated facts, its
mechanisms and its records go to the doc of their area, which the table at its
top names (CLAUDE.md § Code Quality Rules). This holds the budget, and holds
the pointers to the docs and headings they name."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLAUDE_MD = ROOT / "CLAUDE.md"

# "32 KB" as DOCS-AUDIT-1 counts it: 108 267 bytes was its "108.3 KB". 33 000
# since 2026-12-06 (WORDS-APPLY-1): the owner's own words for where a node may
# be reached and for the launcher's firewall rule joined the hard rules, and
# every other line of the file is a rule already.
BUDGET_BYTES = 33_000

# Named in CLAUDE.md, never in the tree: the maintainer's private docs.
_PRIVATE = "docs/private/"
_DOC_DIRS = (ROOT, ROOT / "docs", ROOT / "docs" / "design")

_BACKTICKED = re.compile(r"`([\w./-]+\.md)`(?: § ([^.;:,()|`§\n]+))?")
_QUOTED = re.compile(r"\b([\w-]+\.md) § \"([^\"]+)\"")
_SHORT = re.compile(r"\b([A-Z][A-Z0-9_-]{3,}) § ")
_SECTION = re.compile(r"[^.;:,()|`§\n]*")
# A slice's record ("AGENT-PIN-1 § 5", "SEC-S5 § 18", "B-113") is private and
# carries a number; every other short name must be a doc's stem.
_RECORD = re.compile(r"\d")


def _text() -> str:
    return CLAUDE_MD.read_text(encoding="utf-8")


def _docs(name: str) -> list:
    """The docs a name in CLAUDE.md may mean: the path from the root, else every
    doc of that stem (with or without `.md`) in the doc folders."""
    path = ROOT / name
    if path.exists():
        return [path]
    stem = name[:-3] if name.endswith(".md") else name
    return [d / f"{stem}.md" for d in _DOC_DIRS if (d / f"{stem}.md").exists()]


def _headings(doc: Path) -> list:
    heads, fenced = [], False
    for line in doc.read_text(encoding="utf-8").splitlines():
        if line.startswith("```"):
            fenced = not fenced
        elif line.startswith("#") and not fenced:
            heads.append(line.lstrip("#").strip())
    return heads


def test_claude_md_stays_under_its_budget():
    size = len(CLAUDE_MD.read_bytes())
    assert size <= BUDGET_BYTES, (
        f"CLAUDE.md is {size} bytes, over its budget of {BUDGET_BYTES}. It holds rules and "
        "pointers only. Move the new text — a dated fact, a mechanism, a record, a "
        "\"(since DATE, SLICE)\" clause — to the doc of its area, as the table at the top of "
        "CLAUDE.md names it (the data model: docs/DATABASE_ARCHITECTURE.md; Docker and the "
        "runtime: docs/design/NODE-RUNTIME.md; P2P: P2P_NETWORK.md; profiles and background "
        "work: docs/design/HARDWARE-TIERS.md; releases and images: docs/RELEASING.md; decisions: "
        "PROGRESS.md), and leave in CLAUDE.md the rule alone, in a line or two; the slice's "
        "PROPOSAL names the doc that took the facts.")


def test_every_doc_claude_md_names_exists():
    named = {m.group(1) for m in _BACKTICKED.finditer(_text())}
    missing = sorted(n for n in named if not n.startswith(_PRIVATE) and not _docs(n))
    assert not missing, f"CLAUDE.md names docs the tree does not hold: {missing}"


def test_every_section_claude_md_points_to_is_a_heading_of_its_doc():
    text = _text()
    pointers = [(m.group(1), m.group(2)) for m in _BACKTICKED.finditer(text) if m.group(2)]
    pointers += [(m.group(1), m.group(2)) for m in _QUOTED.finditer(text)]
    pointers += [(m.group(1), _SECTION.match(text, m.end()).group(0)) for m in _SHORT.finditer(text)
                 if _docs(m.group(1)) or not _RECORD.search(m.group(1))]
    assert pointers
    unmatched = []
    for name, section in pointers:
        section = section.strip()
        if name.startswith(_PRIVATE):
            continue
        docs = _docs(name)
        heads = [h for doc in docs for h in _headings(doc)]
        if not section or not docs or not any(h.lower().startswith(section.lower()) for h in heads):
            unmatched.append(f"{name} § {section}")
    assert not unmatched, f"CLAUDE.md points to sections no heading of its doc begins with: {unmatched}"


def test_every_module_of_the_code_map_exists():
    readme = (ROOT / "docs" / "README.md").read_text(encoding="utf-8")
    rows = [line for line in readme.split("## Code map", 1)[1].splitlines() if line.startswith("| `")]
    assert rows
    missing = []
    for row in rows:
        module = row.split(" | ", 1)[0]
        paths = re.findall(r"`([\w./-]+)`", module)
        first = Path(paths[0]).parent
        for path in paths:
            # A bare name beside a path is that path's sibling.
            full = ROOT / (path if "/" in path else first / path)
            if not full.exists():
                missing.append(path)
    assert not missing, f"docs/README.md § Code map names modules the tree does not hold: {missing}"
