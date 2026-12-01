"""The new-password block's meter (backend/static/auth.js `newPassword`), run
as written under Node: the node is asked when the field is left, never at a
keystroke — a request a keystroke would tell a listener on the LAN the
password's length (B-160, the owner's answer of 2026-12-01). While the field
is typed in the meter says nothing it was not told for what the field holds;
the drawn phrase is said at once, unasked. A change while an estimate is out
is asked again at its answer; an answer for a text typed over since is not
told."""

import json
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
SOURCE = (REPO_ROOT / "backend" / "static" / "auth.js").read_text(encoding="utf-8")
BLOCK = SOURCE[SOURCE.index("  const htmlText = "):SOURCE.index("  window.Sautium.auth.newPassword = newPassword;")]

DRIVER = r"""
'use strict';
const kids = new WeakMap();
function el() {
  const e = { hidden: false, dataset: {}, textContent: "", value: "", type: "password", checked: false,
    classList: { toggle() {} }, listeners: {}, parentElement: null,
    addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); },
    dispatchEvent(ev) { (this.listeners[ev.type] || []).forEach((f) => f(ev)); },
    setAttribute() {}, getAttribute() { return "x"; },
    querySelector(sel) {
      const m = kids.get(this) || new Map();
      kids.set(this, m);
      if (!m.has(sel)) { const k = el(); k.parentElement = this; m.set(sel, k); }
      return m.get(sel);
    } };
  return e;
}
const document = { addEventListener() {} };
const window = { Sautium: { auth: { status: () => Promise.resolve() } } };
class NodeChanged extends Error {}
class NodeUnset extends Error {}
let pageWords = { meter_more: "", random_key: ["", ""], password_makes: "", phrase: "" };
const asked = [];                    // the estimates' passwords
const calls = {};                    // every request, by path
let answers = [];                    // resolvers of the estimates out, in order
function boxedPost(path, payload) {
  calls[path] = (calls[path] || 0) + 1;
  if (path.endsWith("phrase")) {
    return Promise.resolve(%(phrase)s);
  }
  asked.push(payload.password);
  return new Promise((resolve) => answers.push(resolve));
}
%(block)s
const tick = () => new Promise((r) => setTimeout(r, 0));
const answer = async (zone, meter) => { answers.shift()({ ok: true, data: { zone, meter } }); await tick(); };
(async () => {
  const root = el();
  const block = newPassword(root, { signed: true, inputs: () => ({ username: "alice", email: "" }) });
  const field = block.field;
  const meter = root.querySelector(".pw-meter");
  const said = () => meter.querySelector("[data-said]").textContent;
  await tick();
  const type = (text) => { field.value = text; field.dispatchEvent(new Event("input")); };
  const leave = () => field.dispatchEvent(new Event("change"));
  const out = {};
  for (const t of ["q", "qu", "qui", "quix"]) type(t);
  out.whileTyped = [...asked];
  out.callsWhileTyped = { ...calls };
  leave();
  out.atLeave = [...asked];
  await answer("word", "ABOUT A DAY");
  out.told = said();
  type("quixo");
  out.afterEdit = said();
  leave();
  type("quixot");                    // typed over while that estimate is out
  await answer("word", "STALE");
  out.stale = said();
  leave();
  type("quixotic");                  // left again, typed again: asked once more at the answer
  leave();
  await answer("word", "FOR QUIXOT");
  out.again = [...asked];
  await answer("clear", "FOR QUIXOTIC");
  out.last = said();
  out.callsAtLeave = { ...calls };
  if (%(drawnOk)s) {
  type("abc1"); leave();
  type("abc12"); leave();            // a change while "abc1" is out ...
  type("abc123");                    // ... and typed in since: not asked at the answer
  await answer("word", "FOR ABC1");
  out.skipped = [asked.slice(-2), said()];
  leave();
  out.skippedThen = asked.slice(-1)[0];
  await answer("word", "FOR ABC123");
  type("door1"); leave();            // the submit's blur asks; the door answers first
  block.said({ zone: "refused", door: "DOOR" });
  await answer("word", "METER");
  out.door = said();
  root.querySelector("[data-pw-use]").dispatchEvent(new Event("click"));
  out.drawn = [said(), field.value, asked.length];
  block.refresh();
  out.refreshDrawn = asked.length;
  type("another one");
  block.refresh();
  out.refreshTyped = asked.slice(-1)[0];
  }
  process.stdout.write(JSON.stringify(out));
})();
"""


DRAWN = '{ ok: true, data: { phrase: "tundra-maple-orbit-kettle", count: "c", meter: "DRAWN" } }'


def _run(phrase: str, drawn_ok: bool) -> dict:
    run = subprocess.run([NODE, "-e", DRIVER % {"block": BLOCK, "phrase": phrase,
                                                "drawnOk": "true" if drawn_ok else "false"}],
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout)


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_meter_asks_when_the_field_is_left_never_at_a_keystroke():
    out = _run(DRAWN, True)
    assert out["whileTyped"] == []
    assert out["callsWhileTyped"] == {"/api/auth/phrase": 1}          # the block's own draw, at its build
    assert out["atLeave"] == ["quix"]
    assert out["told"] == "ABOUT A DAY"
    assert out["afterEdit"] == ""                      # no time it was not told for this text
    assert out["stale"] == ""
    assert out["again"] == ["quix", "quixo", "quixot", "quixotic"]
    assert out["last"] == "FOR QUIXOTIC"
    assert out["skipped"] == [["quixotic", "abc1"], ""]
    assert out["skippedThen"] == "abc123"
    assert out["door"] == "DOOR"                       # the door's words, not an estimate still out
    assert out["drawn"] == ["DRAWN", "tundra-maple-orbit-kettle", 7]     # the drawn phrase: unasked
    assert out["refreshDrawn"] == 7
    assert out["refreshTyped"] == "another one"        # the nickname's change asks for what the field holds


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_phrase_the_node_did_not_draw_is_asked_again_when_the_field_is_left_not_at_a_keystroke():
    """Round 1 of the meter's review: a draw that failed (a node not accepted
    yet, a busy one) was asked again at every keystroke — a count of
    requests on the wire all the same."""
    out = _run("{ ok: false }", False)
    assert out["callsWhileTyped"] == {"/api/auth/phrase": 1}
    assert out["atLeave"] == ["quix"]
    # one at the build, then one a change — two changes with no answer between share one draw
    assert out["callsAtLeave"]["/api/auth/phrase"] == 1 + 3
