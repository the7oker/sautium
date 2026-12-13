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
const fs = require('node:fs'), vm = require('node:vm'), nodeCrypto = require('node:crypto');
const path = process.argv[process.argv.length - 1];
const src = fs.readFileSync(path, 'utf8');
const hasher = fs.readFileSync(require('node:path').join(require('node:path').dirname(path), 'sha256.js'), 'utf8');
const literal = src.slice(src.indexOf('  const notices = {'), src.indexOf('  window.notices = notices;'));
const sha = (text) => nodeCrypto.createHash('sha256').update(text).digest('hex');
function storage() {
  const kept = new Map();
  return { getItem: (k) => (kept.has(k) ? kept.get(k) : null), setItem: (k, v) => kept.set(k, String(v)) };
}
function tab(sessionStorage) {
  const toasted = [], seen = [];
  const context = {
    sessionStorage, window: { dispatchEvent() {} }, CustomEvent: class {}, crypto: nodeCrypto.webcrypto,
    TextEncoder, Uint8Array, noticeCopy: () => ({ title: '', text: '' }), console,
    fetch: async (url) => { seen.push(url); return { ok: true }; },
  };
  vm.runInNewContext(hasher, context);
  vm.runInNewContext(`'use strict';\n${literal}\nthis.notices = notices;`, context);
  context.notices.toast = (t) => toasted.push(t.tag);
  return { notices: context.notices, apply: (items) => context.notices.apply({ items }), toasted, seen };
}
const T = (m) => `2026-12-01T10:0${m}:00+00:00`;
const report = (key, since, act, count, first) => ({ key, report: true, since, kind: 'info', domain: 'assistant',
                                                    data: { act, count, first, at: since } });
const key = 'change.ai_key';
const kept = storage();
const making = tab(kept), other = tab(storage());
for (const t of [making, other]) t.apply([]);
const a = making.notices.ownChange();
const b = making.notices.ownChange();
const runOf = [
  report(key, T(0), sha(a), 1, T(0)),            // its own change
  report(key, T(1), sha(b), 2, T(0)),            // its own again, nobody's between: a run
  report(key, T(1), sha(b), 2, T(0)),            // the stream says it again
  report(key, T(2), sha(sha(b)), 3, T(0)),       // another page sends the hash it read as its name
  report(key, T(3), sha(making.notices.ownChange()), 4, T(0)),   // its own, but after another's
  report(key, T(4), sha(a), 5, T(0)),            // a spent name again
];
for (const r of runOf) for (const t of [making, other]) t.apply([r]);
// a reload of a page that kept its change quiet, and of one whose report came after it
const quietKept = storage();
const before = tab(quietKept);
before.apply([]);
const d = before.notices.ownChange();
before.apply([report(key, T(5), sha(d), 1, T(5))]);
const e = before.notices.ownChange();             // its report lands after the reload
const after = tab(quietKept);
after.apply([]);
after.apply([report(key, T(5), sha(d), 1, T(5))]);
after.apply([report(key, T(6), sha(e), 2, T(5))]);
process.stdout.write(JSON.stringify({
  id: a, distinct: a !== b, making: making.toasted, other: other.toasted,
  before: before.toasted, after: after.toasted, makingSeen: making.seen, otherSeen: other.seen,
  keptPlain: [a, b, d, e].some(x => JSON.stringify([...Array(4)].map((_, i) =>
    [kept, quietKept][i % 2].getItem(['sautiumOwnChanges', 'sautiumQuietChanges'][i >> 1]))).includes(x)) }));
"""


def test_the_making_page_does_not_tell_its_own_changes_nor_mark_them_seen_for_the_others():
    """Its own change, and a run of its own with nobody's between, stay quiet
    there — across a reload too; a copied hash, a spent name and a report
    with another's change in it are told; the other page tells every one;
    nothing is marked seen by a page's silence; storage keeps hashes alone."""
    out = _node(_TABS)
    t = "2026-12-01T10:0{}:00+00:00".format
    assert len(out["id"]) == 32 and out["distinct"]
    assert out["making"] == [t(2), t(3), t(4)]
    assert out["other"] == [t(0), t(1), t(2), t(3), t(4)]
    assert out["before"] == [] and out["after"] == []
    assert out["makingSeen"] == [] and out["otherSeen"] == []
    assert out["keptPlain"] is False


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
const revokeSignInLink = (link) => went.push(`revoke-link:${link}`);
eval(block);
const at = '2026-12-01T10:00:00+00:00', first = '2026-11-30T09:00:00+00:00';
const say = (key, data) => {
  const c = NOTICE_COPY[key]({ key, data: { at, first, count: 1, address: null, ...data } });
  c.action.run();
  return { title: c.title, text: c.text, label: c.action.label };
};
process.stdout.write(JSON.stringify({
  key: say('change.ai_key', { provider: 'anthropic' }),
  keyFrom: say('change.ai_key', { address: '192.0.2.47', count: 3 }),
  claude: say('change.signin.claude', {}),
  codex: say('change.signin.codex', {}),
  email: say('change.email', { email: 'x<y@example.org' }),
  emails: say('change.email', { email: 'z@example.org', count: 2 }),
  made: say('change.invite_link', { change: 'made', label: 'club', rights: ['can_message', 'can_search'] }),
  widened: say('change.invite_link', { change: 'widened', label: '', rights: [] }),
  several: say('change.invite_link', { change: 'made', label: 'club', rights: ['can_message'], count: 3 }),
  link: say('change.sign_in_link', { change: 'made', link: 'L1', minutes: 5, address: '192.0.2.7' }),
  links: say('change.sign_in_link', { change: 'made', link: 'L2', minutes: 5, count: 3 }),
  linkUsed: say('change.sign_in_link', { change: 'used', address: '192.0.2.8' }),
  linksUsed: say('change.sign_in_link', { change: 'used', count: 2 }),
  lbOn: say('change.listenbrainz', { change: 'connected', user: 'x<y', submit: true }),
  lbOff: say('change.listenbrainz', { change: 'disconnected', user: 'z' }),
  reboot: say('change.machine', { change: 'reboot', address: '192.0.2.7' }),
  poweroff: say('change.machine', { change: 'poweroff' }),
  stop: say('change.machine', { change: 'stop' }),
  went,
}));
"""


def test_each_reports_words_say_what_when_from_where_and_where_it_is_undone():
    out = _node(_COPY)
    when = "on [2026-12-01T10:00:00+00:00]"
    assert out["key"]["title"] == "AI key changed" and when + "." in out["key"]["text"]
    assert "(from" not in out["key"]["text"]
    assert ('<span class="num">3</span> times since [2026-11-30T09:00:00+00:00], the last on '
            '[2026-12-01T10:00:00+00:00] (from <span class="num">192.0.2.47</span>)') in out["keyFrom"]["text"]
    assert out["claude"]["title"] == "Claude Code signed in" and out["codex"]["title"] == "Codex signed in"
    assert out["email"]["title"] == "Account email changed" and "x&lt;y@example.org" in out["email"]["text"]
    assert out["emails"]["text"].startswith("This node's email was changed")
    assert "; it is <b>z@example.org</b> now." in out["emails"]["text"]
    assert out["made"]["title"] == "Invite link made"
    assert "can message you and can search your library" in out["made"]["text"]
    assert out["widened"]["title"] == "Invite link widened" and "Untitled link" in out["widened"]["text"]
    assert out["several"]["title"] == "Invite links changed"
    assert out["several"]["text"].startswith('Invite links were made or widened <span class="num">3</span> times')
    assert "the latest, “club”, made: whoever joins with it can message you." in out["several"]["text"]
    assert [out[k]["label"] for k in ("key", "claude", "email", "made")] == [
        "AI assistant", "AI assistant", "Profile", "Invite links"]
    assert out["lbOn"]["title"] == "ListenBrainz connected" and "<b>x&lt;y</b>" in out["lbOn"]["text"]
    assert "what you play is submitted to it" in out["lbOn"]["text"] and when in out["lbOn"]["text"]
    assert out["lbOff"]["title"] == "ListenBrainz disconnected" and out["lbOff"]["label"] == "Profile"
    # the machine restarted or turned off (PI-POWER-1): nothing undoes it, so the words say who may have
    assert out["reboot"] == {"title": "This machine was restarted", "label": "Profile", "text": (
        'A restart of this machine was asked on [2026-12-01T10:00:00+00:00] (from <span class="num">192.0.2.7'
        '</span>). Not you? Sign out every other device in Profile.')}
    assert out["poweroff"] == {"title": "This machine was turned off", "label": "Profile", "text": (
        f"A turn-off of this machine was asked {when}. Not you? Sign out every other device in Profile.")}
    assert out["stop"] == {"title": "Sautium was stopped", "label": "Profile", "text": (
        f"A stop of Sautium was asked {when}. Not you? Sign out every other device in Profile.")}
    # a sign-in link (B-424): who made it holds the token already; its Revoke ends the link the
    # report names, and once one signed a device in, signing the others out is the undo
    assert out["link"] == {"title": "Sign-in link made", "label": "Revoke", "text": (
        'A sign-in link for another device was made on [2026-12-01T10:00:00+00:00] (from <span class="num">'
        '192.0.2.7</span>). It signs in one device, once, within <span class="num">5</span> minutes. Not you? '
        'Then a device you did not pair is signed in here: revoke the link, and sign out every other device in '
        'Profile.')}
    assert out["links"]["title"] == "Sign-in links made"
    assert out["links"]["text"].startswith('Sign-in links were made or used <span class="num">3</span> times')
    assert ": the link made then signs in one device, once, within" in out["links"]["text"]
    assert out["linkUsed"] == {"title": "A sign-in link was used", "label": "Profile", "text": (
        'A sign-in link signed a device in on [2026-12-01T10:00:00+00:00] (from <span class="num">192.0.2.8'
        '</span>). Not you? Then a device you did not pair is signed in here: sign out every other device in '
        'Profile.')}
    assert out["linksUsed"]["text"].startswith(
        'Sign-in links were made or used <span class="num">2</span> times since [2026-11-30T09:00:00+00:00], the '
        'last on [2026-12-01T10:00:00+00:00], when one signed a device in.')
    assert out["went"] == ["more/ai", "more/ai", "more/ai", "more/ai", "more/profile", "more/profile",
                           "invite-links", "invite-links", "invite-links", "revoke-link:L1", "revoke-link:L2",
                           "more/profile", "more/profile", "more/profile", "more/profile", "more/profile",
                           "more/profile", "more/profile"]


def test_each_change_the_web_ui_makes_carries_its_pages_act():
    """The changes' requests name the act their report brings back."""
    js = APP_SHELL.read_text(encoding="utf-8")
    for call in ("boxed('/api/settings/ai/key', { api_key: key, act: notices.ownChange() }",
                 "boxed('/api/p2p/account/email', { email, act: notices.ownChange() }",
                 "boxed(`/api/settings/ai/${agent}/signin`, { ...payload, act: notices.ownChange() })",
                 "act: notices.ownChange(),\n      };",                       # the invite link's body
                 "boxed('/api/profile/listenbrainz', {\n          token, act: notices.ownChange(),",
                 "'/api/profile/listenbrainz?act=' + encodeURIComponent(notices.ownChange())",
                 "fetch(`/api/host/${verb}?act=${encodeURIComponent(notices.ownChange())}`, { method: 'POST' })",
                 "window.Sautium.auth.signInLink(notices.ownChange())"):
        assert call in js, call
    for gone in ("askStepUp", "stepUpField", "_signinGrants", "code_elsewhere", "email_grant"):
        assert gone not in js, gone
