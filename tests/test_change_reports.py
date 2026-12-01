"""The page's side of a change a paired browser makes that acts outside the
node (STEP-UP-PIN-1 §7.3): the report is told on every page of the person's
but the one that made the change — whose own confirmation said it — and that
page does not mark it seen for the others; its words say what, when and,
where the node saw it, from where, and the action opens where it is undone.
The app-shell's own code, run in node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP_SHELL = Path(__file__).resolve().parent.parent / "backend" / "static" / "app-shell.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _node(script: str):
    proc = subprocess.run([shutil.which("node"), "-e", script, "--", str(APP_SHELL)],
                          capture_output=True, check=True)
    return json.loads(proc.stdout)


_TABS = r"""
const fs = require('node:fs'), vm = require('node:vm');
const src = fs.readFileSync(process.argv[process.argv.length - 1], 'utf8');
const literal = src.slice(src.indexOf('  const notices = {'), src.indexOf('  window.notices = notices;'));
function tab() {
  const toasted = [], seen = [];
  const kept = new Map();
  const context = {
    sessionStorage: { getItem: (k) => kept.get(k) || null, setItem: (k, v) => kept.set(k, v) },
    window: { dispatchEvent() {} }, CustomEvent: class {}, crypto: require('node:crypto').webcrypto,
    noticeCopy: () => ({ title: '', text: '' }), console,
    fetch: async (url) => { seen.push(url); return { ok: true }; },
  };
  vm.runInNewContext(`'use strict';\n${literal}\nthis.notices = notices;`, context);
  context.notices.toast = (t) => toasted.push({ key: t.key, tag: t.tag, heard: !!t.heard });
  return { notices: context.notices, apply: (items) => context.notices.apply({ items }), toasted, seen };
}
const making = tab(), other = tab();
for (const t of [making, other]) t.apply([]);
const act = making.notices.ownChange();
const report = (since, act) => ({ key: 'change.ai_key', report: true, since, kind: 'info',
                                  domain: 'assistant', data: { act, count: 1, at: since } });
const first = report('2026-12-01T10:00:00+00:00', act);
for (const t of [making, other]) t.apply([first]);
for (const t of [making, other]) t.apply([first]);                // the stream says it again
// the next change, made elsewhere: news on the page that made the first one
const second = report('2026-12-01T10:05:00+00:00', 'made-on-another-page');
for (const t of [making, other]) t.apply([second]);
process.stdout.write(JSON.stringify({
  act, distinct: making.notices.ownChange() !== act,
  making: making.toasted, other: other.toasted, makingSeen: making.seen, otherSeen: other.seen }));
"""


def test_the_making_page_does_not_tell_its_own_change_nor_mark_it_seen_for_the_others():
    out = _node(_TABS)
    assert len(out["act"]) == 32 and out["distinct"]
    assert out["making"] == [{"key": "change.ai_key", "tag": "2026-12-01T10:05:00+00:00", "heard": True}]
    assert out["other"] == [{"key": "change.ai_key", "tag": "2026-12-01T10:00:00+00:00", "heard": True},
                            {"key": "change.ai_key", "tag": "2026-12-01T10:05:00+00:00", "heard": True}]
    # seen only where the person takes a toast away: never by its own page's silence
    assert out["makingSeen"] == [] and out["otherSeen"] == []


_COPY = r"""
const fs = require('node:fs');
const src = fs.readFileSync(process.argv[process.argv.length - 1], 'utf8');
const block = src.slice(src.indexOf('  function changeWhen(d) {'),
                        src.indexOf("  // A Raspberry Pi whose supply dropped under its voltage"));
const went = [];
const NOTICE_COPY = {};
const escapeHtml = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
const fmtDayHm = (iso) => `[${iso}]`;
const navigate = (to) => went.push(to);
const openInviteTokensSheet = () => went.push('invite-links');
eval(block);
const at = '2026-12-01T10:00:00+00:00', first = '2026-11-30T09:00:00+00:00';
const say = (key, data) => {
  const c = NOTICE_COPY[key]({ key, data: { at, first, count: 1, address: null, ...data } });
  c.action.run();
  return { title: c.title, text: c.text, label: c.action.label };
};
process.stdout.write(JSON.stringify({
  key: say('change.ai_key', { provider: 'anthropic' }),
  keyFrom: say('change.ai_key', { address: '192.168.1.47', count: 3 }),
  claude: say('change.signin.claude', {}),
  codex: say('change.signin.codex', {}),
  email: say('change.email', { email: 'x<y@example.org' }),
  made: say('change.invite_link', { change: 'made', label: 'club', rights: ['can_message', 'can_search'] }),
  widened: say('change.invite_link', { change: 'widened', label: '', rights: [] }),
  went,
}));
"""


def test_each_reports_words_say_what_when_from_where_and_where_it_is_undone():
    out = _node(_COPY)
    when = "on [2026-12-01T10:00:00+00:00]"
    assert out["key"]["title"] == "AI key changed" and when + "." in out["key"]["text"]
    assert "(from" not in out["key"]["text"]
    assert ('<span class="num">3</span> times since [2026-11-30T09:00:00+00:00], the last on '
            '[2026-12-01T10:00:00+00:00] (from <span class="num">192.168.1.47</span>)') in out["keyFrom"]["text"]
    assert out["claude"]["title"] == "Claude Code signed in" and out["codex"]["title"] == "Codex signed in"
    assert out["email"]["title"] == "Account email changed" and "x&lt;y@example.org" in out["email"]["text"]
    assert out["made"]["title"] == "Invite link made"
    assert "can message you and can search your library" in out["made"]["text"]
    assert out["widened"]["title"] == "Invite link widened" and "Untitled link" in out["widened"]["text"]
    assert [out[k]["label"] for k in ("key", "claude", "email", "made")] == [
        "AI assistant", "AI assistant", "Profile", "Invite links"]
    assert out["went"] == ["more/ai", "more/ai", "more/ai", "more/ai", "more/profile",
                           "invite-links", "invite-links"]


def test_each_change_the_web_ui_makes_carries_its_pages_act():
    """The four changes' requests name the act their report brings back."""
    js = APP_SHELL.read_text(encoding="utf-8")
    for call in ("boxed('/api/settings/ai/key', { api_key: key, act: notices.ownChange() }",
                 "boxed('/api/p2p/account/email', { email, act: notices.ownChange() }",
                 "boxed(`/api/settings/ai/${agent}/signin`, { ...payload, act: notices.ownChange() })",
                 "act: notices.ownChange(),\n      };"):                      # the invite link's body
        assert call in js, call
    for gone in ("askStepUp", "stepUpField", "_signinGrants", "code_elsewhere", "email_grant"):
        assert gone not in js, gone
