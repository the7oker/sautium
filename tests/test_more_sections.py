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
    holders = re.search(r"\[data-notice-state\],\s*\.stack-holder \{([^}]*)\}", css)
    assert holders and "display: contents" in holders.group(1)
    assert _rule(css, ".settings-group > .profile-group-label")["padding-top"] == "0"
    assert "margin-bottom" not in _rule(css, ".hqp-section")
    src = _shell()
    assert '<div class="section-body settings-stack"></div>' in src
    assert '<div class="hqp-body settings-stack" id="hqpBody"></div>' in src
    # no group's place is set inline any more: a label or a card spaced by its own style is a patch of the rule
    assert not re.search(r'class="(profile-group-label|form-group)" style="margin-top', src)
    assert "<div style=\"margin-top:calc(14*var(--px));\">" not in src


def test_a_cell_no_tile_fills_is_empty_ground_and_no_button():
    """B-556: with eight tiles the ninth cell showed the grid's own ground,
    the hairlines' colour, and read as a highlighted button. The ground is
    the tiles', and the lines are the tiles' own rings, cut at the edges."""
    css = _css()
    grid, tile = _rule(css, ".more-tiles"), _rule(css, ".more-tile")
    assert grid["background"] == tile["background"] == "var(--color-surface)"
    assert grid["gap"] == "1px" and tile["box-shadow"] == "0 0 0 1px var(--color-divider)"
    assert grid["overflow"] == "hidden"


def _drawer_method(src: str, head: str) -> str:
    start = src.index(f"\n    {head}") + 1
    return src[start:src.index("\n    },\n", start) + len("\n    }")]


TILES_DRIVER = r"""
'use strict';
const escapeHtml = s => String(s);
const hqpHereWaits = () => false;
const SUPPLY_NEEDED_MA = 5000;
%(state)s
%(weak)s
let list = [];
const notices = { list: () => list, get: k => list.find(n => n.key === k) || null };
let _hardware = { machine: 'Raspberry Pi 5 Model B Rev 1.0' };
const line = key => ({ dataset: { tileState: key }, writes: 0, className: '',
  set innerHTML(v) { this.writes += 1; this.html = v; }, get innerHTML() { return this.html; } });
const lines = { machine: line('machine'), support: line('support'), library: line('library') };
const drawer = { el: { querySelectorAll: () => Object.values(lines) }, _here: null,
  %(tile)s,
  %(paint)s };
const look = () => Object.fromEntries(Object.entries(lines).map(([k, l]) =>
  [k, [(l.html || '').replace(/<[^>]*>/g, ''), l.className.split(' ').filter(c => c !== 'more-hint' && c !== 'more-tile-state').join(' '), l.writes]]));
const out = {};
drawer._paintTiles(); out.calm = look();
drawer._paintTiles(); out.again = look();
list = [{ key: 'update.available', data: { release: 'v0.3.6' } }, { key: 'support.request.r1' }];
drawer._paintTiles(); out.offered = look();
drawer._here = { agent: true, here: true, answer: 'stopped', requests: {} };
drawer._paintTiles(); out.stopped = look();
drawer._here = { agent: true, here: true, answer: 'not_answering', requests: {} };
list.push({ key: 'support.request.r2' });
drawer._paintTiles(); out.stuck = look();
list.push({ key: 'hqplayer.dac_gone' });
drawer._paintTiles(); out.dac = look();
_hardware = { ..._hardware, power: { max_current_ma: 3000, undervoltage_since: null } };
drawer._paintTiles(); out.weak = look();
_hardware = { ..._hardware, power: { max_current_ma: 5000, undervoltage_since: null } };
list = list.filter(n => n.key !== 'hqplayer.dac_gone').concat([{ key: 'power.undervoltage' }]);
drawer._paintTiles(); out.dipped = look();
_hardware = { machine: 'Raspberry Pi 5 Model B Rev 1.0' };
drawer._here = { agent: true, here: false, answer: 'stopped', requests: {} };
list = [];
drawer._paintTiles(); out.elsewhere = look();
process.stdout.write(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_tiles_state_line_says_the_most_urgent_and_is_drawn_only_when_it_changes():
    """MORE-IA-2 § 4.1: This machine's line says a weak supply (a supply
    under 5 A read this start, or a dip), then HQPlayer's DAC gone (its
    notice stands only while the output is HQPlayer here and it runs,
    B-415), then HQPlayer here stopped or stuck, then an update offered, else the board as a
    person names it; Support's the requests waiting. A tile with nothing to
    say keeps an empty line; a paint that changes nothing writes nothing
    (the drawer listens to every notices snapshot)."""
    src = _shell()
    at = src.index("\n  const moreDrawer = {")
    drawer = src[at:]
    out = json.loads(subprocess.run([NODE, "-e", TILES_DRIVER % {
        "state": _function(src, "hqpHereState"), "weak": _function(src, "supplyWeak"),
        "tile": _drawer_method(drawer, "_tileState(key) {"),
        "paint": _drawer_method(drawer, "_paintTiles() {")}], capture_output=True, check=True, text=True).stdout)
    assert out["calm"] == {"machine": ["Raspberry Pi 5", "", 1], "support": ["", "", 1], "library": ["", "", 1]}
    assert out["again"] == out["calm"]
    assert out["offered"] == {"machine": ["Update 0.3.6", "attn", 2], "support": ["1 request", "attn", 2],
                              "library": ["", "", 1]}
    assert out["stopped"]["machine"] == ["HQPlayer off", "", 3]
    assert out["stuck"]["machine"] == ["HQPlayer stuck", "bad", 4] and out["stuck"]["support"] == ["2 requests", "attn", 3]
    assert out["dac"]["machine"] == ["HQP DAC gone", "bad", 5]       # the cause of the HQPlayer stuck
    assert out["weak"]["machine"] == ["Weak supply", "bad", 6]               # over the DAC gone
    assert out["dipped"]["machine"] == ["Weak supply", "bad", 6]             # a dip with a 5 A read: no redraw
    # an HQPlayer that is not this machine's says nothing on its tile
    assert out["elsewhere"]["machine"] == ["Raspberry Pi 5", "", 7] and out["elsewhere"]["support"] == ["", "", 4]


DAC_COPY_DRIVER = r"""
'use strict';
const escapeHtml = s => String(s).replace(/</g, '&lt;');
let went = null;
const navigate = to => { went = to; };
const NOTICE_COPY = {};
%(copy)s
const say = data => { const c = NOTICE_COPY['hqplayer.dac_gone']({ key: 'hqplayer.dac_gone', data });
  c.action.run(); return [c.title, c.text, c.action.label, went]; };
process.stdout.write(JSON.stringify({ restarts: say({ card: 'Standa', restarts: true }),
                                      manual: say({ card: '<b>', restarts: false }), bare: say(null) }));
"""


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_dac_gone_notice_names_hqplayers_dac():
    """B-415: Sautium has no output of its own to a DAC, so the toast and the
    row under the DAC on HQPlayer on this machine (the same copy) name
    HQPlayer's; the restart is promised only where the node makes it."""
    src = _shell()
    at = src.index("  NOTICE_COPY['hqplayer.dac_gone'] = n => ({")
    copy = src[at:src.index("\n  });\n", at) + len("\n  });")]
    out = json.loads(subprocess.run([NODE, "-e", DAC_COPY_DRIVER % {"copy": copy}],
                                    capture_output=True, check=True, text=True).stdout)
    assert out["restarts"][0] == "HQPlayer's DAC is disconnected (Standa)"
    assert out["restarts"][1].endswith("Sautium restarts it when the DAC returns.")
    assert out["manual"][0] == "HQPlayer's DAC is disconnected (&lt;b>)"
    assert out["manual"][1].endswith("HQPlayer stops answering until it is restarted.")
    assert out["bare"][0] == "HQPlayer's DAC is disconnected"
    assert out["bare"][2:] == ["HQPlayer on this machine", "more/machine-hqplayer"]
    assert "the DAC is back" not in src and "'DAC gone'" not in src


def test_mores_sections_have_their_addresses_and_the_ways_in_lead_there():
    """MORE-IA-2 § 7: Network, This machine (its HQPlayer page under it),
    Support and My gear are sections with addresses of their own; Sync & P2P's
    old address has no shim (it lands Home). The notices that name a place
    lead to its new home."""
    src = _shell()
    table = src[src.index("const MORE_SCREENS = new Map(["):]
    table = table[:table.index("]);")]
    keys = re.findall(r"\['([\w-]+)',", table)
    assert {"network", "machine", "machine-hqplayer", "support", "gear"} <= set(keys)
    assert "sync" not in keys
    assert re.findall(r"more/sync\b", src) == ["more/sync"]      # the one comment that says it lands Home
    # the tiles, in composition B's order
    tiles = re.findall(r"\['(\w+)',\s*'(more/[\w-]+)',\s*ICON_\w+,", src)
    assert [k for k, _ in tiles] == ["library", "phantoms", "db", "profile", "gear", "ai", "network", "machine", "support"]
    # the DAC's toast leads to HQPlayer on this machine; an update to This machine; the pages' backs
    assert "action: { label: 'HQPlayer on this machine', run: () => navigate('more/machine-hqplayer') }" in src
    assert "Update from More › This machine." in src
    assert "sectionFrame(root, 'HQPlayer on this machine', { back: 'more/machine' })" in src
    for back in ("renderGearSystem", "renderGearAdvisor"):
        body = src[src.index(f"function {back}("):]
        assert "back: 'more/gear'" in body[:body.index("\n  }\n")]
    # Library's enrichment holds Re-analyze synced audio where sharing is on and this machine analyses
    assert "${lib.sharing && localAnalysis ? `<div class=\"form-row\">" in src
    assert 'data-action="go-background">This machine › Background work</button>' in src
