"""backend/static/app-shell.js's Network and Support groups under Node: the
switch for work that goes on whatever P2P sharing says — relaying — shows in
both states of sharing, and the support rows live on Support alone
(MORE-IA-2 § 3.2): its diagnostics switch, what left for support, and a
waiting request's Review. app-shell.js's own functions, run as written;
skipped where Node is not."""

import json
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SOURCE = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")


def _function(head: str) -> str:
    start = SOURCE.index(f"\n  function {head} {{\n") + 1
    return SOURCE[start:SOURCE.index("\n  }\n", start) + len("\n  }")]


GROUP = "settingsGroup({ label = '', rows = '', card = '', line = '', buttons = '', extra = '', attrs = '', cardAttrs = '' } = {})"

DRIVER = r"""
'use strict';
const OPTION = [{ id: 0, label: 'Off' }];
const AUTO_SYNC_OPTIONS = OPTION, ANNOUNCE_LIMIT_OPTIONS = OPTION, CARRY_LIMIT_OPTIONS = OPTION;
const SETTINGS_ICONS = { chev: '' };
const escapeProfileHtml = s => String(s ?? '');
const fmtRelative = () => 'now', fmtNum = n => String(n);
const _syncCadenceLine = () => '';
const identityLabel = () => '', identityDetail = () => '';
const gateLabel = () => '', gateDetail = () => '';
const SHARING_ON_LINE = '', SHARING_OFF_LINE = '';
const PROFILE_ICONS = { chev: '' }, escapeHtml = escapeProfileHtml;
%(group)s
%(render)s
%(terms)s
const out = {};
for (const sharing of [true, false]) {
  out[sharing ? 'sharing on' : 'sharing off'] = _renderNetworkSettings(
    { p2p_enabled: sharing, relay_enabled: true, support: { enabled: true, requests: [{ id: 'r1' }] },
      host_agent: true, background_enrichment: true, reanalyze_imported: true,
      terms: { version: 1, accepted: [], not_now: 1, ask: false } });
}
process.stdout.write(JSON.stringify(out));
"""


def test_relaying_keeps_its_switch_whatever_sharing_says_and_network_holds_the_network_alone():
    proc = subprocess.run([NODE, "-e", DRIVER % {"group": _function(GROUP),
                                                 "render": _function("_renderNetworkSettings(sync)"),
                                                 "terms": _function("_renderTermsGroup(terms)")}],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    for state, html in json.loads(proc.stdout).items():
        assert html.count('data-action="toggle-relay"') == 1, state
        # the network's data terms: read and accepted on Network, whatever sharing says
        assert html.count('data-action="open-terms"') == 1, state
        # moved: the support rows to Support, Background work and Headroom to
        # This machine, Re-analyze synced audio to Library
        for gone in ('toggle-support', 'review-support', 'host-diagnostics', 'toggle-bg-enrich',
                     'toggle-reanalyze', 'data-sync-load'):
            assert gone not in html, (state, gone)
    on = json.loads(proc.stdout)["sharing on"]
    assert [label for label in ("Sharing", "Relay", "Now", "Data terms")
            if f'profile-group-label">{label}<' in on] == ["Sharing", "Relay", "Now", "Data terms"]
    assert on.index('profile-group-label">Now<') < on.index('profile-group-label">Data terms<')


SUPPORT_DRIVER = r"""
'use strict';
const escapeProfileHtml = s => String(s ?? ''), escapeHtml = escapeProfileHtml;
const PROFILE_ICONS = { chev: '' };
const SITE_PATHS = { privacy: '/privacy/', guides: '/guides/' };
const siteLink = p => p;
const linkRow = (label) => `<a>${label}</a>`;
const fmtRelative = () => 'now';
const supportLine = () => 'Write any time';
const friendUrlKey = f => f.chat_key;
const nodeIdentity = { line: () => 'Your node is proving it is a real new node.' };
%(group)s
%(label)s
%(detail)s
%(help)s
%(sees)s
const request = { id: 'r1', scopes: ['system', 'chat'], structural: ['system'], content: ['chat'] };
const friend = { source: 'master', chat_key: 'abcd' };
const out = {};
for (const enabled of [true, false]) {
  out[`enabled ${enabled}`] = supportHelpGroup({ support: { enabled, requests: [request] } }, friend)
    + supportSeesGroup({ support: { enabled, requests: [request] } });
}
out.none = supportHelpGroup({ support: { enabled: true, requests: [] } }, friend);
out.unknown = supportHelpGroup({ support: { enabled: true, requests: [] } }, null);
process.stdout.write(JSON.stringify(out));
"""


def test_a_support_request_waiting_is_reviewed_from_support_while_diagnostics_are_on():
    """A request that waits for the person's decision: Support's Ask for help
    says so and its Review opens the request sheet — only while diagnostics
    are on; else it says what went. The switch shows either way. Write to
    Support opens the contact's chat; where the node knows no contact yet,
    its identity's line says why."""
    proc = subprocess.run([NODE, "-e", SUPPORT_DRIVER % {
        "group": _function(GROUP), "label": _function("supportLabel(s)"), "detail": _function("supportDetail(s)"),
        "help": _function("supportHelpGroup(sync, friend)"), "sees": _function("supportSeesGroup(sync)")}],
        capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["enabled true"].count('data-action="review-support" data-guide="support_request"') == 1
    assert 'data-action="review-support"' not in out["enabled false"]
    assert "Sent to Support" in out["enabled false"]
    for html in (out["enabled true"], out["enabled false"]):
        assert html.count('data-action="toggle-support"') == 1
        assert 'data-action="write-support"' in html and "Write any time" in html
    assert 'data-action="review-support"' not in out["none"] and "Sent to Support" in out["none"]
    assert 'data-action="write-support"' not in out["unknown"]
    assert "proving it is a real new node" in out["unknown"]
