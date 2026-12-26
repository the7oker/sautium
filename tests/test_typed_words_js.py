"""What a person typed is his until the node has it, and a limit is known in
the field before the send (B-586), run as the page runs it under Node —
skipped where Node is not.

- A field's limit is counted as the node counts it and never cuts the text
  (a long log pasted to Support was refused by the node after it had left the
  field, and nothing was said).
- The words of a screen left stay until the node has taken them.
- One character of Han, kana or Hangul is a search, and one sign."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))
NODE = shutil.which("node")
SOURCE = (ROOT / "backend/static/app-shell.js").read_text(encoding="utf-8").replace("\r\n", "\n")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _block(head: str, end: str = "\n  }\n") -> str:
    start = SOURCE.index(f"\n  {head}") + 1
    return SOURCE[start:SOURCE.index(end, start) + len(end)]


CODE = "\n".join((
    _block("const typedHere = {", "\n  };\n"), _block("function fieldLimit("), _block("function httpError("),
    _block("function unreachableCopy("), _block("function unansweredWords("),
    _block("function cameTooLate("), _block("const CAME_TOO_LATE", ";\n"), _block("async function refusalWords("),
    _block("const enoughToSearch", ";\n"), _block("const enoughForNetwork", ";\n")))

DRIVER = r"""
'use strict';
const fmtNum = n => String(n);
const window = { Sautium: { auth: { clocksApart: () => null } } };
%(code)s
(async () => {
  const out = {};
  const field = { value: '', heard: null, addEventListener(name, fn) { this.heard = fn; } };
  const line = { hidden: null, textContent: '', red: null, classList: { toggle: (c, on) => { line.red = on; } } };
  const limit = fieldLimit(field, line, 100, 'too long for one message');
  out.field = ['', 'a'.repeat(89), 'a'.repeat(90), 'a'.repeat(100), 'a'.repeat(101),
               '\u{1F3B5}'.repeat(100), '  ' + 'a'.repeat(100) + '\n'].map(text => {
    field.value = text;
    field.heard();
    return [line.hidden, line.textContent, line.red, limit.over(), field.value === text];
  });

  typedHere.hold('chat:1', 'half a mess');
  typedHere.hold('chat:1', 'half a message');
  typedHere.taken('chat:1', 'half a mess');                // the node took the words of before
  out.held = [typedHere.get('chat:1')];
  typedHere.hold('gear.notes:1', '');                      // emptied on purpose: words too
  out.held.push(typedHere.get('gear.notes:1'));
  typedHere.taken('chat:1', 'half a message');
  out.held.push(typedHere.get('chat:1') === undefined);

  const answer = (status, body) => ({ status, json: async () => { if (body === undefined) throw new Error(); return body; } });
  out.refused = [await refusalWords(answer(403, { detail: 'You blocked them.' })),
                 await refusalWords(answer(422, { detail: [{ msg: 'x' }] })), await refusalWords(answer(502))];

  const asked = ['', 'a', 'і', 'ab', '空', 'あ', 'ア', '비', 'ㅂ', '1', '々', '÷', '+', ' '];
  out.search = asked.map(enoughToSearch);
  out.network = asked.map(enoughForNetwork);
  process.stdout.write(JSON.stringify(out));
})();
"""


@pytest.fixture(scope="module")
def out() -> dict:
    proc = subprocess.run([NODE, "-e", DRIVER % {"code": CODE}], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_a_limit_is_said_in_the_field_and_cuts_nothing(out):
    empty, below, near, full, past, symbols, spaces = out["field"]
    assert empty[0] and below[0]
    assert near == [False, "90 of 100 characters", False, False, True]
    assert full == [False, "100 of 100 characters", False, False, True]
    assert past == [False, "101 of 100 characters — too long for one message", True, True, True]
    # as the node counts: code points, without the space around the text
    assert symbols[1:4] == ["100 of 100 characters", False, False]
    assert spaces[1:4] == ["100 of 100 characters", False, False]


def test_the_pages_limits_are_the_nodes():
    from routers.p2p import SendMessageRequest
    from routers.profile import GearUpdate, ProfileUpdate

    def of(model, field):
        return next(m.max_length for m in model.model_fields[field].metadata if hasattr(m, "max_length"))
    for name, bound in (("MESSAGE_MAX", of(SendMessageRequest, "content")),
                        ("GEAR_NOTES_MAX", of(GearUpdate, "notes")), ("BIO_MAX", of(ProfileUpdate, "bio"))):
        assert int(re.search(rf"const {name} = (\d+);", SOURCE).group(1)) == bound, name


def test_what_was_typed_stays_until_the_node_has_those_words(out):
    assert out["held"] == ["half a message", "", True]


def test_a_refusal_is_said_in_the_nodes_own_words_where_it_gave_any(out):
    assert out["refused"] == ["You blocked them.", "The node answered with an error (HTTP 422).",
                              "The node answered with an error (HTTP 502)."]


def test_a_character_that_is_a_name_by_itself_is_a_search(out):
    """空, 宇 and 비 are whole titles, and so are ÷ and +; a Latin or a
    Cyrillic letter, a digit and a Hangul letter alone are the start of one."""
    assert out["search"] == [False, False, False, True, True, True, True, True, False, False, True,
                             True, True, False]
    assert "q.length < 2" not in SOURCE        # every field that searches the library asks the one rule


def test_another_nodes_catalogue_is_asked_what_it_answers(out):
    """One Han, kana or Hangul character, as the node that answers has it
    (mb_slice_queries.searchable); a lone sign it would refuse."""
    assert out["network"] == [False, False, False, True, True, True, True, True, False, False, True,
                              False, False, False]
