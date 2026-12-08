"""More as MORE-IA-2 drew it (MORE-BUILD-1): the shell's fixes the design's
findings named — a capped drawer's rows never shrink (F21), the bottom nav is
one height whatever grows its label (F22), "1 hour ago" (F23), no assistant's
button over a section's row controls (F20, the owner's Q8). The functions run
under Node where it is installed."""

import json
import re
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
STATIC = REPO_ROOT / "backend" / "static"


def _css() -> str:
    return re.sub(r"/\*.*?\*/", "", (STATIC / "style.css").read_text(encoding="utf-8"), flags=re.S)


def _shell() -> str:
    return (STATIC / "app-shell.js").read_text(encoding="utf-8")


def _rule(css: str, selector: str) -> dict:
    body = re.search(r"(?:^|[{};])\s*" + re.escape(selector) + r"\s*\{([^{}]*)\}", css, re.S).group(1)
    return {k.strip(): v.strip() for k, v in (d.split(":", 1) for d in body.split(";") if ":" in d)}


def _function(src: str, head: str) -> str:
    start = src.index(f"\n  function {head}(") + 1
    return src[start:src.index("\n  }\n", start) + 4]


def test_a_capped_drawer_keeps_every_row_its_height():
    """F21: the drawer's list is a flex column capped at the room; at the cap
    every row shrank to its 56 and a two-line label spilled over the next."""
    assert _rule(_css(), ".more-row")["flex-shrink"] == "0"


def test_the_bottom_nav_is_one_height_whatever_its_labels_hold():
    """F22: the nav's tabs had a min-height and grew with a zoomed label,
    while the drawer's cap and every clearance count --nav-h: the nav then
    covered the sheet's bottom. The phone's tab is --nav-h tall; the rail's
    stack as before."""
    css = _css()
    tab = _rule(css, ".nav-tab")
    assert tab["height"] == "var(--nav-h)" and "min-height" not in tab
    tablet = re.search(r"@media \(min-width: 600px\) \{\s*(\.nav-tab \{[^}]*\})", css).group(1)
    assert tablet == ".nav-tab { height: auto; min-height: calc(56 * var(--px)); padding-block: var(--space-2); }"


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_relative_time_says_one_hour_and_one_day():
    """F23: "1 hours ago" between 60 and 90 minutes, "1 days ago" likewise."""
    script = _function(_shell(), "fmtRelative") + """
    const ago = s => new Date(Date.now() - s * 1000).toISOString();
    console.log(JSON.stringify([30, 600, 3700, 5300, 7300, 90000, 129000, 200000].map(s => fmtRelative(ago(s)))));
    """
    out = json.loads(subprocess.run([NODE, "-e", script], capture_output=True, check=True).stdout)
    assert out == ["moments ago", "10 min ago", "1 hour ago", "1 hour ago", "2 hours ago", "1 day ago",
                   "1 day ago", "2 days ago"]


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_no_assistant_button_on_more_sections():
    """F20, Q8: More's sections put their controls at the right edge, where
    the floating button covered one; it is hidden there as on Friends. An
    entity's page under More keeps it, and so does every other tab."""
    src = _shell()
    fab = _function(src, "updateFabVisibility")
    script = """
    const ENTITY_KINDS = new Set(['artist', 'album', 'release-group', 'chat', 'genre', 'session']);
    const FAB_HIDDEN_ROUTES = new Set(['friends']);
    let hash = '', _aiProviderCount = 1, sheet = null, ai = null, _windowRoot = null, currentRoute = '';
    const fabEl = { hidden: false };
    const classes = new Set();
    global.document = {
      getElementById: () => fabEl, querySelector: () => null,
      body: { classList: { toggle: (c, on) => on ? classes.add(c) : classes.delete(c) } } };
    const parseHash = () => hash;
    """ + fab + """
    const out = {};
    for (const h of ['home', 'more/machine', 'more/hqplayer', 'more/artist/abc', 'friends', 'discovery']) {
      hash = h; updateFabVisibility(h.split('/')[0]);
      out[h] = { shown: !fabEl.hidden, noFab: classes.has('no-fab') };
    }
    console.log(JSON.stringify(out));
    """
    out = json.loads(subprocess.run([NODE, "-e", script], capture_output=True, check=True).stdout)
    assert out == {"home": {"shown": True, "noFab": False}, "more/machine": {"shown": False, "noFab": True},
                   "more/hqplayer": {"shown": False, "noFab": True},
                   "more/artist/abc": {"shown": True, "noFab": False},
                   "friends": {"shown": False, "noFab": True}, "discovery": {"shown": True, "noFab": False}}


def test_a_settings_screen_is_a_stack_of_groups_one_gap_apart():
    """MORE-IA-2 § 5.3 (the owner's Q9: 24): the gap between groups is the
    stack's row-gap, never a neighbour's margin — the adjacency rules are
    gone, a standing state or a holder between two groups is no box, a
    group's label has no gap of its own above it, and every section's body
    and HQPlayer's are such stacks."""
    css = _css()
    stack = _rule(css, ".settings-stack")
    assert (stack["display"], stack["flex-direction"], stack["row-gap"]) == ("flex", "column", "var(--space-5)")
    assert re.search(r"--space-5:\s*calc\(24 \* var\(--px\)\)", (STATIC / "tokens.css").read_text(encoding="utf-8"))
    assert ".form-group + .form-group" not in css and ".btn-row + .form-group" not in css
    holders = re.search(r"\.settings-stack > \[data-notice-state\],\s*\.settings-group > \[data-notice-state\],\s*"
                        r"\.stack-holder \{([^}]*)\}", css)
    assert holders and "display: contents" in holders.group(1)
    assert _rule(css, ".settings-group > .profile-group-label")["padding-top"] == "0"
    assert "margin-bottom" not in _rule(css, ".hqp-section")
    src = _shell()
    assert '<div class="section-body settings-stack"></div>' in src
    assert '<div class="hqp-body settings-stack" id="hqpBody"></div>' in src
    # no group's place is set inline any more: a label or a card spaced by its own style is a patch of the rule
    assert not re.search(r'class="(profile-group-label|form-group)" style="margin-top', src)
    assert "<div style=\"margin-top:calc(14*var(--px));\">" not in src
