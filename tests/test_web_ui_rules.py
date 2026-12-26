"""Rules of the Web UI that one stylesheet block or one function carries, pinned
as their words (the look itself is checked in a headless browser at 360 and
390 px, in the slice's record): a press selects nothing of the app's chrome
(BACKLOG B-90), the HQPlayer picker's row is two lines (B-88), the AI
canonization list never cuts a name (B-86), and a toast's "HQPlayer settings"
opens the HQPlayer screen at one picker (B-89). The functions run under Node
where it is installed."""

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
STATIC = REPO_ROOT / "backend" / "static"


def _css() -> str:
    """The stylesheet without its comments."""
    return re.sub(r"/\*.*?\*/", "", (STATIC / "style.css").read_text(encoding="utf-8"), flags=re.S)


def _shell() -> str:
    return (STATIC / "app-shell.js").read_text(encoding="utf-8")


def _rule(css: str, selector: str) -> dict:
    """The declarations of the first rule whose selector is exactly `selector`."""
    body = re.search(r"(?:^|[{};])\s*" + re.escape(selector) + r"\s*\{([^{}]*)\}", css, re.S).group(1)
    return {k.strip(): v.strip() for k, v in (d.split(":", 1) for d in body.split(";") if ":" in d)}


def test_a_press_selects_nothing_that_takes_a_tap():
    """B-90: on a phone a press on an Output row selected its text and raised
    the copy menu. Everything that takes a tap — the press feedback's own
    list, so a control that joins it dips and selects nothing — is
    unselectable everywhere and calls up no touch menu; no double-tap zooms
    (touch-action composes down from the document)."""
    css = _css()
    taps = re.search(r":where\(button, a\[href\], select, summary,([^)]*)\)\s*\{(.*?)\n\}", css, re.S)
    selectors = {s.strip() for s in ("button, a[href], select, summary," + taps.group(1)).split(",")}
    assert {"button", "a[href]", "select", "summary", '[role="button"]', ".track-row", ".q-row", ".friend-row",
            ".form-row.is-clickable", ".add-gear-result", ".artist-tile", ".album-tile"} <= selectors
    body = taps.group(2)
    for declaration in ("user-select: none;", "-webkit-user-select: none;", "-webkit-touch-callout: none;",
                        "filter: var(--own-filter, none);"):
        assert declaration in body, declaration
    assert "html, body { touch-action: manipulation; }" in css


def test_on_a_touch_screen_only_prose_and_fields_select():
    """...and on a touch screen the whole app is chrome: the body selects
    nothing, and what is there to be read or typed opts back in — a Why?
    sheet and every dialog, the assistant's answers, a chat's messages, a
    bio, HQPlayer's log, every field. A mouse keeps its selection."""
    css = _css()
    block = re.search(r"@media \(pointer: coarse\) \{\n(.*?)\n\}\n", css, re.S).group(1)
    assert _rule(block, "body") == {"user-select": "none", "-webkit-user-select": "none",
                                    "-webkit-touch-callout": "none"}
    prose = re.search(r":where\(([^)]*)\)\s*\{([^}]*)\}", block, re.S)
    selects = {s.strip() for s in prose.group(1).split(",")}
    assert {"input", "textarea", "[contenteditable]", ".confirm-sheet", ".ai-msg-prose", ".bubble", ".bio",
            ".hqp-log"} <= selects
    assert "user-select: text;" in prose.group(2) and "-webkit-user-select: text;" in prose.group(2)
    # a link inside that prose selects with it, on a desktop too: the rule after the tap list (which makes
    # every link a control) names the same prose
    links = re.search(r":where\(([^)]*)\) a\[href\]\s*\{([^}]*)\}", css, re.S)
    assert {s.strip() for s in links.group(1).split(",")} == selects - {"input", "textarea", "[contenteditable]"}
    assert {k.strip(): v.strip() for k, v in (d.split(":", 1) for d in links.group(2).split(";") if ":" in d)} == {
        "user-select": "text", "-webkit-user-select": "text"}
    assert css.index(links.group(0)) > css.index(":where(button, a[href], select, summary,")
    # outside that block the body is left alone: a desktop selects what it could before
    assert "user-select" not in _rule(css.replace(block, ""), "body")
    # no control is given its selection back by a rule of its own
    for m in re.finditer(r"([^{}]+)\{[^{}]*user-select:\s*(text|auto|all)[^{}]*\}",
                         css.replace(block, "").replace(links.group(0), "")):
        assert not re.search(r"(^|[\s,>])(button|a)\b|-row\b|-btn\b", m.group(1)), m.group(1).strip()


def test_what_is_copied_has_a_button_and_one_handler():
    """...and what a person may need to copy carries a button: the page's one
    copy handler ([data-copy-text], [data-copy-from]) with the
    selection-based fallback the plain-HTTP origin needs, appended inside an
    open dialog (everything outside a modal dialog is inert). Its attributes
    are its own: the copy buttons the page had before (`data-copy`,
    `data-copy-code`, `data-share-copy`, each with its own listener) are not
    its to answer — it said "Could not copy" over a copy that worked."""
    shell = _shell()
    assert shell.count("e.target.closest('[data-copy-text], [data-copy-from]')") == 1
    assert "closest('[data-copy]," not in shell and "btn.dataset.copy " not in shell
    copy = shell[shell.index("  async function copyText(text) {"):shell.index("  window.copyText = copyText;")]
    assert "document.execCommand('copy')" in copy and "dialog[open]" in copy
    # an attempt's details and HQPlayer's log (support asks for them), a sign-in's one-time code
    assert shell.count("""copyButtonHtml('data-copy-from=".hqp-diag"',""") == 2
    assert 'copyButtonHtml(`data-copy-text="${escapeProfileHtml(sg.code)}"`' in shell


def test_the_pickers_row_is_two_lines():
    """B-88: a filter's row was three lines on a phone, the third holding ⓘ
    alone. The pick button is the whole row; ⓘ and the star lie over the end
    of its first line (ⓘ first), each a 44 design-px target; the name's line
    keeps their width clear and wraps — never cut; the facts take the second
    line across the row. The modulator's picker is the same row."""
    css, shell = _css(), _shell()
    name, side = _rule(css, ".hqp-sheet-row-name"), _rule(css, ".hqp-sheet-side")
    assert (name["grid-column"], name["grid-row"]) == ("1 / -1", "1")
    assert (side["grid-column"], side["grid-row"]) == ("2", "1") and "flex-direction" not in side
    for button in (".hqp-sheet-star", ".hqp-sheet-info"):
        rule = _rule(css, button)
        assert rule["width"] == rule["height"] == "calc(44 * var(--px))", button
    head, title = _rule(css, ".hqp-sheet-row-head"), _rule(css, ".hqp-sheet-row-title")
    assert "var(--side)" in head["padding-right"] and title["overflow-wrap"] == "anywhere"
    assert _rule(css, '.hqp-sheet-row[data-side="2"]') == {"--side": "calc(88 * var(--px))"}
    for rule in (name, head, title):
        assert "white-space" not in rule and "text-overflow" not in rule
    assert ".is-starless" not in css and "is-starless" not in shell
    row = shell[shell.index("    const rowHtml = (r, bracketed) => {"):shell.index("    function paint() {")]
    assert 0 < row.index('class="hqp-sheet-info"') < row.index('class="hqp-sheet-star')
    assert "data-side=\"${(info ? 1 : 0) + (filter ? 1 : 0)}\"" in row


def test_the_canonization_list_cuts_no_name():
    """B-86: the names were cut (with an ellipsis) and a row with a long
    reason showed none at all — the reason, set not to wrap, took the line
    and the names shrank to nothing. A row is a column: the names wrap, what
    happened and the model's reason have lines of their own."""
    css = _css()
    row = _rule(css, ".canon-log-row")
    assert row["flex-direction"] == "column" and row["min-height"] == "calc(44 * var(--px))"
    assert _rule(css, ".canon-names")["flex-wrap"] == "wrap"
    canon = css[css.index(".form-group.canon-log"):css.index(".toast-inline {")]
    assert "nowrap" not in canon and "ellipsis" not in canon and "overflow: hidden" not in canon
    assert _rule(css, ".canon-log-row .from,\n.canon-log-row .to,\n.canon-pick .from,\n.canon-pick .to"
                 )["overflow-wrap"] == "anywhere"


_CANON = r"""
const fs = require('node:fs'), vm = require('node:vm');
const shell = fs.readFileSync(process.argv[process.argv.length - 1], 'utf8');
const a = shell.indexOf('  let _aiCanonShown = [];'), b = shell.indexOf('  // AI canonization tier — toggle');
if (a < 0 || b < 0) throw new Error('the canonization list was not found');
const opened = [];
const escape = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const ctx = { escapeProfileHtml: escape,
              openModal: html => { opened.push(html.replace(/\s+/g, ' '));
                                   return { el: { querySelector: () => ({ addEventListener() {}, focus() {} }) },
                                            close() {} }; } };
vm.runInNewContext(shell.slice(a, b) + '\nthis.row = canonRowHtml; this.details = openCanonDetails;', ctx);
const items = JSON.parse(fs.readFileSync(0, 'utf8'));
const rows = items.map((it, i) => ctx.row(it, i).replace(/\s+/g, ' '));
items.forEach(it => ctx.details(it));
process.stdout.write(JSON.stringify({ rows, opened }));
"""

CANDS = [{"gid": "g-1", "name": "Northlight", "comment": "Finnish ambient duo"},
         {"gid": "g-2", "name": "Northlight", "comment": "Canadian folk singer"}]
EVIDENCE = {"albums": "Harbour Lights", "genres": "Ambient", "folder": "Electronic/Ambient/Northlight/2009 - Harbour Lights"}


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_canonization_row_says_what_happened_and_opens_its_details():
    """B-86: a row under the same name says what happened — the link, with
    MusicBrainz's disambiguation, which tells the namesake picked — and is
    never folded into a count; a rename shows both names; a pick the name
    guard refused says the guard's reason, the model's own beside it. Each
    row is a button that opens its details: the candidates weighed with the
    pick marked, what the model was shown, the artist on MusicBrainz. A
    library's name is escaped."""
    same = {"from": "Northlight", "to": "Northlight", "verdict": "canonized", "conf": "high", "gid": "g-1",
            "why": "Ambient candidate matches Ambient folder, Harbour Lights releases", "comment": "Finnish ambient duo",
            "proposed": False, "guard": None, "candidates": CANDS, "evidence": EVIDENCE}
    renamed = {**same, "from": "Cafe <del> Sol", "to": "Café del Sol", "comment": "", "gid": "g-9", "candidates": []}
    refused = {**same, "from": "Harbour Town Orchestra", "to": "Northlight Trio", "verdict": "guard-rejected", "guard": "name",
               "why": "folder names Northlight Trio", "comment": "Norwegian jazz trio", "gid": "g-7", "proposed": True}
    proc = subprocess.run([NODE, "-e", _CANON, "--", str(STATIC / "app-shell.js")],
                          input=json.dumps([same, renamed, refused]).encode(), capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    row = out["rows"]
    assert all(r.startswith('<button class="canon-log-row') and f'data-canon="{i}"' in r for i, r in enumerate(row))
    assert 'class="from"' not in row[0] and '<span class="to">Northlight</span>' in row[0]
    assert "Linked to its MusicBrainz artist · Finnish ambient duo" in row[0]
    assert '<span class="canon-why">Ambient candidate matches Ambient folder, Harbour Lights releases</span>' in row[0]
    assert "Cafe &#60;del&#62; Sol" in row[1] and "Café del Sol" in row[1] and "canon-what" not in row[1]
    assert 'class="canon-log-row rejected"' in row[2] and "Not applied: the name guard" in row[2]
    assert "folder names Northlight Trio" in row[2]
    sheet = out["opened"]
    assert "is now linked to its MusicBrainz artist; the name did not change" in sheet[0]
    assert '<li class="is-picked">Northlight — Finnish ambient duo · its pick</li>' in sheet[0]
    assert "<li>Northlight — Canadian folk singer</li>" in sheet[0]
    assert "Electronic/Ambient/Northlight/2009 - Harbour Lights" in sheet[0]
    assert 'href="https://musicbrainz.org/artist/g-1" target="_blank" rel="noopener"' in sheet[0]
    assert "None under this spelling." in sheet[1] and "<del>" not in sheet[1]
    assert "Nothing was changed: the name guard applies a pick only when" in sheet[2]
    assert "It proposed the name itself" in sheet[2] and "that artist as: Norwegian jazz trio" in sheet[2]


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_pick_the_ai_was_not_sure_of_says_it_was_not_applied_and_what_musicbrainz_holds():
    """AI-CANON-2: a run applies only the AI's surest picks. A pick it was
    fairly or far from sure of says it waits for the owner under Not sure
    (AI-CANON-UNSURE-1); one he said it is not, named again, says so. Its
    details name what MusicBrainz holds of each candidate as the AI was shown
    it — how it holds the name, its releases, the library's album among them,
    its recordings — and the library's own titles."""
    cands = [{**CANDS[0], "via": "sort name", "groups": 12, "album": ["Harbour Lights"],
              "recordings": ["Tidewater 5:01"]},
             {**CANDS[1], "via": "reading", "groups": 1, "album": [], "recordings": []}]
    med = {"from": "Northlight", "to": "Northlight", "verdict": "unsure", "conf": "med", "gid": "g-1",
           "why": "album among its releases", "comment": "Finnish ambient duo", "proposed": False, "guard": None,
           "candidates": cands, "evidence": {**EVIDENCE, "titles": "Tidewater 5:02"}}
    low = {**med, "conf": "low", "gid": "g-2", "comment": "Canadian folk singer", "why": "the name alone"}
    refused = {**med, "verdict": "refused", "conf": "high"}
    proc = subprocess.run([NODE, "-e", _CANON, "--", str(STATIC / "app-shell.js")],
                          input=json.dumps([med, low, refused]).encode(), capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    row, sheet = out["rows"], out["opened"]
    assert 'class="canon-log-row unsure"' in row[0] and 'class="canon-log-row unsure"' in row[1]
    assert "Not applied: the AI was not sure. It waits for you under Not sure." in row[0]
    assert "Not applied: the AI was far from sure. It waits for you under Not sure." in row[1]
    assert "Linked to its MusicBrainz artist" not in row[0] + row[1]
    waits = ("but was not sure, so nothing was changed. It waits under Not sure, where you can apply it or say "
             "it is not this one. The name is asked again when what the AI is shown of it changes.")
    assert waits in sheet[0] and waits in sheet[1]
    assert 'class="canon-log-row rejected"' in row[2] and "Not applied: you said it is not this artist." in row[2]
    assert ("The AI named “Northlight” for the library's “Northlight” again, but you said it is not that "
            "artist, so nothing was changed.") in sheet[2].replace("&#39;", "'")
    assert ('<span class="canon-holds">MusicBrainz sorts it under this name · 12 releases · '
            'has your album Harbour Lights · records Tidewater 5:01</span>') in sheet[0]
    assert '<span class="canon-holds">1 release</span>' in sheet[0]
    assert "Tidewater 5:02" in sheet[0]


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_an_albums_row_names_the_album_and_the_release_group_and_says_whose_it_is():
    """AI-CANON-ALBUM: an album's row names the library's album and the
    MusicBrainz release group, says it is an album and whose; a pick the AI
    was not sure of says how a run applies it, a refused one why. Its details
    say what it was shown of the album and every release group it weighed —
    its best release, how many of the album's tracks it holds, the pick
    marked, a group that cannot be picked said so — and open the group on
    MusicBrainz."""
    cands = [{"gid": "rg-1", "name": "Harbour Lights", "kind": "Album, first 2009, 3 official releases",
              "release": "2009 Finland · CD · 10 tracks · cat. NL 01", "fits": 9, "of": 10, "pickable": True},
             {"gid": "rg-2", "name": "Harbour Lights <Live>", "kind": "Album · Live, first 2011",
              "release": "2011 · 2×CD · 22 tracks", "fits": 3, "of": 10, "pickable": False}]
    bound = {"kind": "album", "album_id": "a-1", "from": "Harbour Lights (Remaster)", "to": "Harbour Lights",
             "artist": "Northlight", "verdict": "canonized", "conf": "high", "gid": "rg-1",
             "why": "nine positions in order", "candidates": cands,
             "evidence": {"folder": "Ambient/Northlight/Harbour Lights", "positions": 10}}
    med = {**bound, "verdict": "unsure", "conf": "med"}
    refused = {**bound, "verdict": "guard-rejected", "gid": "rg-2", "to": "Harbour Lights <Live>"}
    proc = subprocess.run([NODE, "-e", _CANON, "--", str(STATIC / "app-shell.js")],
                          input=json.dumps([bound, med, refused]).encode(), capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    row, sheet = out["rows"], out["opened"]
    assert '<span class="from">Harbour Lights (Remaster)</span>' in row[0]
    assert "Album by Northlight: linked to its MusicBrainz release group." in row[0]
    assert "Album by Northlight. Not applied: the AI was not sure. It waits for you under Not sure." in row[1]
    assert 'class="canon-log-row rejected"' in row[2] and "Harbour Lights &#60;Live&#62;" in row[2]
    assert "does not hold enough of the album&#39;s tracks at their lengths" in row[2]
    assert "is now linked to MusicBrainz's release group “Harbour Lights”" in sheet[0]
    assert ('<li class="is-picked">Harbour Lights · its pick<span class="canon-holds">Album, first 2009, '
            '3 official releases · 2009 Finland · CD · 10 tracks · cat. NL 01 · holds 9 of the album\'s 10 '
            'tracks</span></li>') in sheet[0].replace("&#39;", "'")
    assert "named like the album; cannot be picked" in sheet[0]
    assert "<dt>Folder</dt><dd>Ambient/Northlight/Harbour Lights</dd><dt>Tracks</dt><dd>10</dd>" in sheet[0]
    assert 'href="https://musicbrainz.org/release-group/rg-1" target="_blank" rel="noopener"' in sheet[0]
    assert ("but was not sure, so nothing was changed. It waits under Not sure, where you can apply it or say "
            "it is not this one. The album is asked again") in sheet[1]
    assert "Nothing was changed: a pick is applied only when one of the group's releases holds" in sheet[2]


_SETTINGS_AT = r"""
const fs = require('node:fs'), vm = require('node:vm');
const shell = fs.readFileSync(process.argv[process.argv.length - 1], 'utf8');
const a = shell.indexOf('  let hqpPickerWanted = null;'), b = shell.indexOf('  async function renderHqplayerSettings(root) {');
if (a < 0 || b < 0) throw new Error('the picker intent was not found');
const went = [];
let hash = 'home', mounted = true;
let routed = () => {};
const ctx = { navigate: h => { went.push(['navigate', h]); hash = h; }, parseHash: () => hash,
              document: { contains: () => mounted },
              window: { addEventListener: (type, fn) => { if (type === 'sautium:route') routed = fn; } } };
vm.runInNewContext(shell.slice(a, b) + `
  this.at = openHqpSettingsAt; this.openers = HQP_PICKER_OPENERS;
  this.mount = (load) => { hqpScreenMounted = load ? { screen: {}, load } : null; };
  this.wanted = () => hqpPickerWanted;`, ctx);
const out = [];
ctx.at('filter'); out.push([ctx.wanted(), went.splice(0)]);                 // from another screen
routed(); out.push([ctx.wanted()]);                                         // ...the route arrived there: the wish stands
hash = 'home'; routed(); out.push([ctx.wanted()]);                          // the person went elsewhere first: no wish left
hash = 'more/hqplayer'; ctx.mount(() => went.push(['load'])); ctx.at('rate'); out.push([ctx.wanted(), went.splice(0)]);
mounted = false; ctx.at('modulator'); out.push([ctx.wanted(), went.splice(0)]);   // a screen no longer in the document
process.stdout.write(JSON.stringify({ out, openers: ctx.openers }));
"""


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_hqplayer_settings_from_a_toast_opens_the_screen_at_one_picker():
    """B-89: the toast's action names a picker; the HQPlayer screen's next
    draw opens it, once — the route leads there from another screen, the
    mounted screen is drawn again — as the person's own tap on its row."""
    proc = subprocess.run([NODE, "-e", _SETTINGS_AT, "--", str(STATIC / "app-shell.js")], capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    got = json.loads(proc.stdout)
    assert got["out"] == [["filter", [["navigate", "more/hqplayer"]]], ["filter"], [None], ["rate", [["load"]]],
                          ["modulator", [["navigate", "more/hqplayer"]]]]
    assert got["openers"] == {"filter": '[data-action="open-filter"]', "modulator": 'button[data-knob="shaper"]',
                              "rate": 'button[data-knob="rate"]'}
    shell = _shell()
    body = shell[shell.index("    function renderBody(body, s) {"):shell.index("  // Modal sheet: HQPlayer's full filter")]
    # this draw's alone: taken at its top, opened at its end, a waiting control opening nothing
    assert body.index("hqpPickerWanted = null;") < body.index("const st = s.state || {};")
    assert "if (opener && !opener.disabled) opener.click();" in body
    # a state that arrives after the person left draws nothing and opens nothing
    load = shell[shell.index("    async function load() {\n      const fresh = claimFresh('hqp.load');"):shell.index(
        "    function renderBody(body, s) {")]
    assert load.index("if (!document.contains(screen)) return;") < load.index("renderBody(body, s);")
    for selector in got["openers"].values():
        marker = selector.split('"')[1]
        assert marker in body or f"data-knob=\"${{knob}}\"" in body, selector


def test_the_variant_picker_has_a_row_of_its_own():
    """B-133: the album header's pill stood on the artist's line wherever a
    short name and the short "All variants · best per track" fit beside each
    other — the artist line is an inline button, and so was the pill. It is
    a block-level box under the artist and the composer line, in every
    layout (no media rule makes it inline again)."""
    css = _css()
    toggle = _rule(css, ".album-variant-toggle")
    assert toggle["display"] in ("flex", "block", "grid")
    assert toggle["width"] == "fit-content"
    for body in re.findall(r"\.album-variant-toggle\s*\{([^{}]*)\}", css):
        assert not re.search(r"display\s*:\s*inline", body)
    head = _shell()
    meta = head[head.index('<div class="album-meta-block">'):]
    meta = meta[:meta.index('<div class="album-meta-row">')]
    assert meta.index("${creditHtml}") < meta.index("${composerHtml}") < meta.index("${variantHtml}")


def _specificity(selector: str) -> int:
    """Classes, attributes and pseudo-classes of a selector without ids —
    the column every rule over a button differs in."""
    bare = re.sub(r"::[\w-]+", "", selector)
    return len(re.findall(r"\.[\w-]|\[|:(?!:)", bare))


def test_a_disabled_primary_button_is_dim_on_a_neutral_fill_wherever_it_stands():
    """PI-NODE-2E H4: half an amber fill still read as a button; a disabled
    primary takes the dim look of a disabled HQPlayer chip (its text dim, on
    the recessed fill a chip has, inside its hairline) — no colour of its
    own, and no later or stronger rule over a primary button gives it its
    amber back."""
    css = _css()
    rules = [([s.strip() for s in head.split(",")], body)
             for head, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)]
    disabled = [(sels, body) for sels, body in rules if ".btn-primary:disabled" in sels]
    assert len(disabled) == 1
    decls = lambda body: {k.strip(): v.strip() for k, v in (d.split(":", 1) for d in body.split(";") if ":" in d)}
    sels, look = disabled[0][0], decls(disabled[0][1])
    chip = next(decls(body) for selectors, body in rules if ".hqp-chip-btn" in selectors)
    assert look["color"] == _rule(css, ".hqp-chip-btn:disabled")["color"] == "var(--color-text-dim)"
    assert look["background"] == chip["background"] == "var(--color-surface-lo)"
    assert look["border"] == "1px solid var(--color-divider)" and "opacity" not in look
    # every rule that paints a primary button where a disabled one stands is out-ranked by this one
    for selectors, decl in rules:
        if not re.search(r"(^|[;\s])(background|color|border)\s*:", decl):
            continue
        for sel in selectors:
            last = re.split(r"[\s>+~]+", sel)[-1]
            if ".btn-primary" not in last or ":" in last:
                continue
            assert _specificity(sel) < 2 or f"{sel}:disabled" in sels, sel


def test_a_sheet_taller_than_the_screen_keeps_its_top_in_reach():
    """WIZARD-WORDS-1 F2: the overlay centred its sheet by align-items, so a
    sheet taller than the screen (the first-run setup on a phone) overflowed
    upward as well, past where the dialog's scroll reaches — the title and
    the first sentence cut off. Auto margins centre one that fits and give
    the overflow to the end alone (drawn at 360 × 780 in the record)."""
    css = _css()
    assert _rule(css, ".confirm-overlay[open] > .confirm-sheet") == {"margin": "auto"}
    assert _rule(css, ".confirm-overlay[open]")["display"] == "flex"


def test_the_link_lost_strip_stands_over_the_windows_it_would_be_dimmed_by():
    """B-576: on a wide screen the strip that says the node is away lay under
    a section's window and its scrim. There it stands over the More card and
    the window — whose cards start beneath it — and under the task overlays;
    the phone's strip stays where it was, a window left open as the browser
    shrinks starting beneath it. Drawn at 1440 and 360 in the record."""
    css = _css()
    tablet = css[css.index("@media (min-width: 600px) {"):css.index("@media (min-width: 1024px) {")]
    phone = css.replace(tablet, "")
    layer = lambda part, selector: int(_rule(part, selector)["z-index"])          # noqa: E731
    assert layer(phone, ".notice-strip") < layer(phone, ".more-overlay")
    assert (layer(tablet, ".more-overlay") < layer(tablet, ".route-window") < layer(tablet, ".notice-strip")
            < layer(phone, ".add-gear-overlay"))
    assert _rule(phone, ".route-window")["inset"] == "var(--strip-h) 0 0"
    assert "var(--strip-h)" in _rule(tablet, ".route-window")["padding-top"]
    drawer = _rule(tablet, ".more-overlay .drawer")
    assert "var(--strip-h)" in drawer["top"] and "var(--strip-h)" in drawer["max-height"]


_VOID = {"area", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


def _children(markup: str, cls: str) -> list:
    """The classes of the direct element children of the first element of class `cls`."""
    found, depth = [], None

    class Walk(HTMLParser):
        def handle_starttag(self, tag, attrs):
            nonlocal depth
            if tag in _VOID:
                if depth == 1:
                    found.append(dict(attrs).get("class", ""))
                return
            if depth is None:
                if cls in (dict(attrs).get("class") or "").split():
                    depth = 1
                return
            if depth == 1:
                found.append(dict(attrs).get("class", ""))
            if depth > 0:
                depth += 1

        def handle_endtag(self, tag):
            nonlocal depth
            if depth and tag not in _VOID:
                depth -= 1

    Walk().feed(markup)
    return found


def test_now_playings_card_shows_the_player_whole_on_a_short_window():
    """B-468: at 1280 × 800 the card cut Now Playing's transport row at its
    bottom edge, Play half hidden — the cover took its full 360 whatever the
    window's height. On the tablet the player (the cover through the
    transport row; Similar tracks follow it, outside) is bounded by the card
    less a bottom inset, and the cover alone gives up what its lines need,
    down to half the card; there the player stands taller than the bound by
    its lines' height, measured by the sheet, so Similar tracks follow the
    transport row and never lie over it, and the card scrolls. The phone's
    sheet is untouched: its cover never shrinks. The look is pinned by the
    record's shots (360, 818, 1280 × 800, 1280 × 1024, 1920 × 1080, and
    844 × 390 and 1280 × 480 scrolled to the end)."""
    markup = (STATIC / "index.html").read_text(encoding="utf-8")
    assert _children(markup, "np-screen") == ["np-player", "np-similar", "np-spacer"]
    assert _children(markup, "np-player") == ["np-cover-block", "np-below"]
    assert _children(markup, "np-below")[-1] == "np-transport"

    css = _css()
    assert _rule(css, ".np-cover-block")["flex-shrink"] == "0"          # the phone's: the first rule
    tablet = css[css.index("@media (min-width: 600px) {"):css.index("@media (min-width: 1024px) {")]
    sized = tablet[tablet.index("@supports (container-type: size) {"):]
    player = _rule(sized, ".np-player")
    assert player["max-height"] == "calc(100% - var(--np-inset))"
    assert player["min-height"] == "calc(var(--window-w) / 2 + var(--np-inset) + var(--np-below-h))"
    block = _rule(sized, ".np-cover-block")
    # its basis its own width, what a scrollbar leaves: the card's would leave that strip under the cover
    assert (block["flex"], block["aspect-ratio"], block["min-height"], block["container-type"]) == \
        ("0 1 auto", "1", "0", "size")
    sheet = _shell()
    sheet = sheet[sheet.index("  const sheet = {"):sheet.index("\n  };\n", sheet.index("  const sheet = {"))]
    assert "const lines = this.el.querySelector('.np-below');" in sheet
    assert "this.el.style.setProperty('--np-below-h', `${entry.borderBoxSize[0].blockSize}px`);" in sheet


AUTH = STATIC / "auth.js"


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_info_button_says_what_it_opens_and_unfolds_in_place():
    """§4: ⓘ is a real button after its sentence — out of any form's submit,
    named for its subject, `aria-expanded` and `aria-controls` the paragraph
    it unfolds; a sentence with nothing more has none to press. Text is
    escaped."""
    src = AUTH.read_text(encoding="utf-8")
    fns = "\n".join(src[src.index(f"  {head}"):src.index("\n  }\n", src.index(f"  {head}")) + 4]
                    for head in ("let saidSeq = 0;\n  function say(", ))
    html_text = re.search(r"  const htmlText = .*?\n.*?;\n", src, re.S).group(0)
    script = html_text + fns + r"""
    const out = [say("Pick <one>", "The rest & more", { about: "the email" }), say("A warning", "", { warn: true })];
    process.stdout.write(JSON.stringify(out));
    """
    out = json.loads(subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True).stdout)
    first, warning = out
    ids = re.findall(r'aria-controls="([\w-]+)"', first)
    assert len(ids) == 1 and f'<span class="info-more" id="{ids[0]}" hidden>The rest &amp; more</span>' in first
    assert '<button type="button" class="info-btn" aria-expanded="false"' in first
    assert 'aria-label="More about the email"' in first and "Pick &lt;one&gt;" in first
    assert re.search(r'class="info-btn"[^>]*\shidden>', warning) and 'class="say warn"' in warning
    # the one listener: a second click of a double-click does not fold what it opened
    listener = src[src.index('const btn = e.target.closest && e.target.closest(".info-btn");'):]
    assert "if (!btn || e.detail > 1) return;" in listener[:200]
    assert 'btn.setAttribute("aria-expanded", String(open));' in listener[:600]
    # Enter in the setup form submits from a field, never from a button such as ⓘ
    assert 'if (e.key === "Enter" && !(e.target.closest && e.target.closest("button"))) attempt();' in src


# -- B-223: a section window draws its header at its mount, its body when the data comes -----------

def _renderer(src: str, head: str) -> str:
    start = re.search(rf"\n  (?:async )?function {head}\(", src).start() + 1
    return src[start:src.index("\n  }\n", start)]


def test_every_section_draws_its_header_before_its_first_read():
    """A section window was its scrim and an empty card until its renderer's
    first fetch settled (WEB-FIXES-1 Q1): each section's frame — the title
    and the way back — is drawn before anything is awaited, its body painted
    into the frame (a refusal said there), and no section draws a "Loading…"
    or a whole <section> of its own over the header."""
    src = (STATIC / "app-shell.js").read_text(encoding="utf-8")
    table = src[src.index("const MORE_SCREENS = new Map(["):src.index("]);", src.index("const MORE_SCREENS"))]
    renderers = re.findall(r"\b(render\w+)\(root", table)
    assert len(renderers) == 18
    shared = _renderer(src, "filesByReason")     # the two pages of files, each by its reason
    assert "sectionFrame(root" in shared and "root.innerHTML" not in shared
    assert "await " not in shared[:shared.index("sectionFrame(root")]
    for name in renderers:
        body = _renderer(src, name)
        first_await = body.index("await ")
        if name == "renderHqplayerSettings":
            assert body.index('<header class="hqp-head">') < first_await, name
        else:
            assert re.search(r"\b(sectionFrame|gearFrame|filesByReason)\(root", body[:first_await]), name
            assert "root.innerHTML" not in body, name
        assert "Loading…" not in body, name       # HQPlayer's load() is inside its renderer


# -- FLUID-SCALE-1: the phone design is one picture at every phone width ---------------------------

_RAW_PX = re.compile(r"(?<![\w.#-])-?(\d*\.?\d+)px\b")

# A raw px length the design keeps, each for its reason (selector, property)
_RAW_PX_KEPT = {
    (".home-row-sentinel", "flex"): "the shelf's end marker an observer watches, never drawn",
    (".home-row-sentinel", "width"): "the shelf's end marker an observer watches, never drawn",
    (".home-row-sentinel", "height"): "the shelf's end marker an observer watches, never drawn",
    (".gadv-target-sep", "width"): "a divider: a hairline",
    (".more-tiles", "gap"): "the hairlines between More's tiles: the grid's gap, where the tiles' rings lie",
    (".more-tile", "box-shadow"): "the hairlines between More's tiles: each tile's ring over the grid's gap",
}
# A text's shadow and the cover buttons' drop-shadows: offsets of a pixel or two and a blur, no box drawn. A
# box-shadow is a ring or a lift, sized in --px like the box it draws around
_SHADOWS = ("text-shadow", "--own-filter")
# A px length the scripts set at run time, each from a measurement of the page or not drawn (a line holding it)
_RUNTIME_PX_KEPT = {
    "puck.offsetHeight / 2) + 'px'": "the guide's puck, placed from two measured boxes",
    "row.style.top = dy + 'px'": "the queue row under the finger: the finger's own travel",
    "setProperty('--sheet-drag', `${y}px`)": "a sheet under the finger: the finger's own travel, or the screen's "
                                             "height it leaves by",
    "rootMargin: '0px 200px 0px 0px'": "the shelf observer's prefetch distance, never drawn",
    "rootMargin: `0px 0px -${covered}px 0px`": "the line the guide's puck rests on, as measured: what lies under it "
                                               "was not shown",
    "`${strip.offsetHeight}px`": "the status strip's measured height",
    "setProperty('--np-below-h'": "Now Playing's lines under the cover, measured: the card's floor on the tablet",
}
_RUNTIME_PX = re.compile(r"""\+\s*['"]px['"]|\}px|\dpx['"`]""")


def _raw_px_in(css: str, sheet: str) -> list:
    """Every raw px length of a stylesheet that is not a zero, a hairline, a
    shadow, an SVG viewBox origin, the root's own size or a kept one."""
    found = []
    for head, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        selector = head.strip()
        for decl in body.split(";"):
            if ":" not in decl:
                continue
            prop, value = (part.strip() for part in decl.split(":", 1))
            for number in _RAW_PX.findall(value):
                if float(number) == 0:
                    continue
                if (prop.startswith(("border", "outline")) and not prop.endswith(("radius", "offset"))
                        and float(number) == 1):
                    continue                    # a hairline stays one device-crisp pixel
                if prop in _SHADOWS or prop.startswith(("--shadow", "--glow")):
                    continue                    # a shadow draws no box; its blur reads the same
                if prop == "transform-origin" and "view-box" in body:
                    continue                    # the SVG viewBox's own units
                if selector == ":root" and prop == "font-size":
                    continue                    # the root's rule: --base and the width make the px
                if (selector, prop) in _RAW_PX_KEPT:
                    continue
                found.append(f"{sheet}: {selector} {{ {prop}: {value} }}")
    return found


def test_the_phone_design_is_one_picture_at_every_width():
    """FLUID-SCALE-1 (the owner's decisions of 2026-12-07 and -08): the root
    font-size follows the viewport's width inside each layout's band, so a
    screen shows its layout's base design scaled to its width — the phone's
    360 under 600 (no floor), the tablet frame's 818 from 600 to 1023, the
    desktop frame's 1280 from 1024, held from its limit, 1920 — and a check
    at a band's base width is a check of every width in it. That holds
    while every length the design draws is in --px: a raw px (a row's 3px accent, a ring's 1.5px, a nudge, an icon's
    width attribute) stays the same on a wider phone while all around it
    grows, and a breakpoint inside the phone range would switch to another
    picture between two phones. Kept
    in px: a zero, a hairline's 1px, a shadow, an SVG viewBox origin, the
    root's own rule and the few in _RAW_PX_KEPT, each with its reason. The
    text is the design's size too (the owner's word, 2026-12-07): no
    browser's own text zoom rescales it, Chrome for iOS's inline one on
    <body> included, and no script writes one. The rendered proof is
    `scripts/ui-shots.mjs --proportion`, wider against 360 and --text-zoom
    1.5 against none (static CLAUDE.md § "Scaling model")."""
    found = []
    for sheet in ("tokens.css", "style.css"):
        css = re.sub(r"/\*.*?\*/", "", (STATIC / sheet).read_text(encoding="utf-8"), flags=re.S)
        # any length a query names (min-/max-width, a range, em at the browser's 16 px), never one a phone in
        # portrait has: the frame opens at 600, the compact/medium boundary
        for query in re.findall(r"@(?:media|container)[^{]*", css):
            for size, unit in re.findall(r"([\d.]+)(px|r?em)\b", query):
                assert float(size) * (1 if unit == "px" else 16) >= 600, \
                    f"{sheet}: a breakpoint inside the phone range: {query.strip()}"
        found += _raw_px_in(css, sheet)
    tokens = re.sub(r"/\*.*?\*/", "", (STATIC / "tokens.css").read_text(encoding="utf-8"), flags=re.S)
    root = _rule(tokens, ":root")
    # each band its base design scaled to the width: the phone under 600 (no floor), the tablet frame from 600,
    # the desktop frame from 1024 up to its limit
    assert " ".join(root["font-size"].split()) == "calc(100vw / var(--design-viewport) * var(--base))"
    assert (root["--base"], root["--design-viewport"], root["--frame-base"], root["--tablet-viewport"],
            root["--frame-viewport"], root["--frame-max"]) == ("13", "360", "16", "818", "1280", "1920")
    tablet = re.search(r"@media \(min-width: 600px\) \{(.*)", tokens, re.S).group(1)
    assert " ".join(_rule(tablet, ":root")["font-size"].split()) == \
        "calc(100vw / var(--tablet-viewport) * var(--frame-base))"
    desktop = re.search(r"@media \(min-width: 1024px\) \{(.*)", tokens, re.S).group(1)
    assert " ".join(_rule(desktop, ":root")["font-size"].split()) == \
        "calc(min(100vw, var(--frame-max) * 1px) / var(--frame-viewport) * var(--frame-base))"
    css = _css()
    adjusts = {}
    for selector, body in re.findall(r"(?:^|(?<=[{};]))\s*(html|body)\s*\{([^{}]*)\}", css):
        for decl in body.split(";"):
            if "text-size-adjust" in decl:
                prop, value = (part.strip() for part in decl.split(":", 1))
                adjusts[(selector, prop)] = value
    assert adjusts == {("html", "-webkit-text-size-adjust"): "100%", ("html", "text-size-adjust"): "100%",
                       ("body", "-webkit-text-size-adjust"): "100% !important",
                       ("body", "text-size-adjust"): "100% !important"}, adjusts
    assert css.count("text-size-adjust") == 4, "a text-size-adjust beside the lock"
    for page in ("app-shell.js", "index.html", "auth.js", "player.js"):
        src = (STATIC / page).read_text(encoding="utf-8")
        assert not re.search(r"text-?size-?adjust", src, re.I), f"{page} writes a text size adjust"
        for style in re.findall(r'style="([^"]*)"', src):
            found += [f"{page}: style=\"{style}\"" for n in _RAW_PX.findall(re.sub(r"\b1px solid\b", "", style))
                      if float(n)]
        for line in src.splitlines():
            if _RUNTIME_PX.search(line) and not any(kept in line for kept in _RUNTIME_PX_KEPT):
                found.append(f"{page}: a px length set at run time: {line.strip()}")
        # an icon's width and height attributes are CSS px: each size has its rule in design-pixels
        for tag in re.findall(r"<svg\b[^>]*>", src):
            for attr, size in re.findall(r'\s(width|height)="(\d+(?:\.\d+)?)"', tag):
                rule = f':where(svg[{attr}="{size}"]) {{ {attr}: calc({size} * var(--px)); }}'
                if rule not in css:
                    found.append(f"{page}: <svg {attr}=\"{size}\"> has no `{rule}`")
    assert not found, "\n".join(found)


_PUCK_RAISE = (".form-group:has([data-guide-scroll].is-guided),\n"
               ".hqp-section:has([data-guide-scroll].is-guided),\n"
               ".btn-row:has(> [data-guide-scroll].is-guided)")


def test_a_control_the_puck_points_at_hides_it():
    """B-409: the puck lands on the screen's centre line, under the control it
    points at, and its ring and shadow showed beside a control narrower than
    the screen (Profile's Update, Support's Review, HQPlayer's Import library).
    The block the control stands in hides it — its card, or on no card its own
    row of buttons — raised over the rail while the control is guided, in the
    one stacking context they share. Every control that takes a puck stands in
    such a block; a new one fails here until it does."""
    css, shell = _css(), _shell()
    raise_ = _rule(css, _PUCK_RAISE)
    assert raise_["position"] == "relative"
    assert int(raise_["z-index"]) > int(_rule(css, ".guide-rail")["z-index"])
    # the blocks own the raise: no control is raised over the rail on its own
    for control in (".btn.is-guided", ".btn-link.is-guided", ".profile-btn.is-guided", ".hqp-chip-btn.is-guided"):
        assert not re.search(re.escape(control) + r"\s*(?:,[^{]*)?\{[^}]*z-index", css), control

    def body(start, end):
        return shell[shell.index(start):shell.index(end)]

    def in_a_button_row(m):
        return re.search(r'<div class="btn-row[^"]*"[^>]*>\s*$', shell[m.start() - 200:m.start()])

    # where each one's markup puts it in a raised block
    blocks = {
        # the rows of a settings card: settingsGroup draws them in a .form-group
        "update": lambda m: m.group(0) in body("  function hwSoftwareRow(", "  function machineSautiumGroup(")
        and "rows: hwSoftwareRow(hw, host)" in body("  function machineSautiumGroup(", "  function machinePowerRows("),
        "support_request": lambda m: m.group(0) in body("  function supportHelpGroup(", "  function supportSeesGroup(")
        and "return settingsGroup({ label: 'Ask for help', rows: write" in shell,
        "hqp_library": lambda m: '<section class="hqp-section">' in shell[m.start():m.start() + 600]
        and '<div class="hqp-fav-strip">${libChips}</div>' in shell[m.start():m.start() + 900],
        "ai_signin": in_a_button_row,
        "analyse_library": in_a_button_row,
        # the last row of Profile's Listening services, the card opened under its marked label
        "listening_accounts": lambda m: "</section>" not in body(
            '<div class="profile-group-label" data-guide="listening_accounts">Listening services</div>\n'
            '        <div class="form-group">', m.group(0)),
    }
    assert 'const box = rows ? `<div class="form-group"' in body("  function settingsGroup(", "  const _sectionSubs")
    seen = []
    for m in re.finditer(r"<(?:button|div) ([^>]*\bdata-guide-scroll\b[^>]*)>", shell):
        task = re.search(r'data-guide="([^"]+)"', m.group(1)).group(1)
        seen.append(task)
        assert task in blocks, f"{task}: a control that takes a puck in no block the rail goes under"
        assert blocks[task](m), task
    assert set(seen) == set(blocks)
