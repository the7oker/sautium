"""backend/static/player.js's transport primitives under Node: a word the
output did not take is said to the person through the shell's one reporter
(reportPlaybackResult) — once, and only in the output's own words. Skipped
where Node is not."""

import json
import shutil
import subprocess
import sys
import types

import pytest

from tests.conftest import REPO_ROOT

if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

from hqplayer_client import PlaybackState, TrackStatus  # noqa: E402
from playback import hqp_diagnostics as diag  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from playback.queue import QueueItem  # noqa: E402
from tests.test_hqp_backend import (_closed, _queue_stays_in_memory, _wait, fake,  # noqa: E402,F401
                                    listens, output, traced)

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

_DRIVER = r"""
const fs = require('node:fs'), vm = require('node:vm');
const reported = [];
const window = {
  addEventListener() {}, dispatchEvent() {},
  reportPlaybackResult: async (resp) => { reported.push(resp ? resp.status : null); return false; },
};
const document = { readyState: 'loading', addEventListener() {}, visibilityState: 'visible' };
const fetch = async () => ({ ok: false, status: 409,
                             json: async () => ({ detail: 'HQPlayer is not answering' }) });
vm.runInNewContext(fs.readFileSync(process.argv[process.argv.length - 1], 'utf8'), {
  window, document, fetch, crypto: require('node:crypto').webcrypto, CustomEvent: class {}, AbortController,
  console: { warn() {}, log() {}, error() {} }, setTimeout, clearTimeout,
});
(async () => {
  const out = {};
  for (const word of JSON.parse(fs.readFileSync(0, 'utf8'))) {
    reported.length = 0;
    await (word === 'seek' ? window.playerSeek(60) : window.playerCmd(word));
    out[word] = reported.slice();
  }
  process.stdout.write(JSON.stringify(out));
})();
"""



def _no_look(backend, slot=None):
    """The manager's look before a start (PlaybackManager.before_start), for a
    stand-in manager: these tests are about what the output answers."""

def test_a_pause_a_stop_or_a_seek_the_output_did_not_take_is_said():
    """A Pause, a Stop or a Seek the route answers it did not take —
    HQPlayer building, or not answering past a short silence — is said, as a
    Play is: the music goes on, and the person must know their word did not
    go."""
    words = ["pause", "stop", "seek", "play"]
    proc = subprocess.run(
        [NODE, "-e", _DRIVER, "--", str(REPO_ROOT / "backend" / "static" / "player.js")],
        input=json.dumps(words).encode(), capture_output=True, check=True)
    assert json.loads(proc.stdout) == {w: [409] for w in words}, proc.stdout


_TAKEN = r"""
const fs = require('node:fs'), vm = require('node:vm');
const reported = [];
const window = {
  addEventListener() {}, dispatchEvent() {},
  reportPlaybackResult: async (resp, body, word) => { reported.push([resp.status, body, word]); return false; },
};
const document = { readyState: 'loading', addEventListener() {}, visibilityState: 'visible' };
const spec = JSON.parse(fs.readFileSync(0, 'utf8'));
const fetch = async () => ({ ok: true, status: 200, json: async () => spec.answer });
vm.runInNewContext(fs.readFileSync(process.argv[process.argv.length - 1], 'utf8'), {
  window, document, fetch, crypto: require('node:crypto').webcrypto, CustomEvent: class {}, AbortController,
  console: { warn() {}, log() {}, error() {} }, setTimeout, clearTimeout,
});
(async () => {
  const out = {};
  for (const word of spec.words) {
    reported.length = 0;
    await (word === 'seek' ? window.playerSeek(60) : window.playerCmd(word));
    out[word] = reported.slice();
  }
  process.stdout.write(JSON.stringify(out));
})();
"""


def _taken(answer, words):
    proc = subprocess.run(
        [NODE, "-e", _TAKEN, "--", str(REPO_ROOT / "backend" / "static" / "player.js")],
        input=json.dumps({"answer": answer, "words": words}).encode(), capture_output=True, check=True)
    return json.loads(proc.stdout)


def test_a_word_the_output_refused_in_its_own_words_is_said():
    """The route took the word to the output, and the output refused it in
    its own words (HQPlayer's `result="Error"`): HTTP 200 with ok false and
    the refusal. Said, as a word the route refused is — the music goes on."""
    words = ["pause", "stop", "seek", "play", "next", "previous"]
    refused = {"ok": False, "refusal": "HQPlayer refused Pause"}
    assert _taken(refused, words) == {w: [[200, refused, w]] for w in words}


def test_a_word_the_output_took_is_said_to_nobody():
    words = ["pause", "seek", "play"]
    assert _taken({"ok": True}, words) == {w: [] for w in words}
    assert _taken({"ok": True, "starts": {"index": 2}}, words) == {w: [] for w in words}


# The person's side, end to end: the route's answer and the status the
# real backend gives, fed to the real player.js and the real reporter and
# status listeners of app-shell.js; the toasts a person sees are counted

_SHELL = r"""
const fs = require('node:fs'), vm = require('node:vm');
const [playerPath, shellPath] = process.argv.slice(-2);
const shell = fs.readFileSync(shellPath, 'utf8');
const cut = (from, to) => {
  const a = shell.indexOf(from), b = shell.indexOf(to, a);
  if (a < 0 || b < 0) throw new Error('marker not found: ' + (a < 0 ? from : to));
  return shell.slice(a, b);
};
const spec = JSON.parse(fs.readFileSync(0, 'utf8'));
const npHandlers = [], toasts = [];
let calls = 0;
// notices.toast as it shows them: one with the key of a toast still up
// takes it over in place (`calls` counts every one asked for); a lasting
// toast whose condition ended goes (resolve: the one raised for its tag)
const toast = t => {
  calls += 1;
  const i = t.key ? toasts.findIndex(x => x.key === t.key) : -1;
  if (i >= 0) toasts[i] = t; else toasts.push(t);
};
const resolve = (key, tag) => {
  const i = toasts.findIndex(x => x.key === key && (tag == null || x.tag === tag));
  if (i >= 0) { gone.push(toasts[i]); toasts.splice(i, 1); }
};
const gone = [];
const ctx = {
  window: { addEventListener() {}, dispatchEvent() {} },
  document: { readyState: 'loading', visibilityState: 'visible',
              addEventListener(type, fn) { if (type === 'np-update') npHandlers.push(fn); } },
  fetch: async (url) => {
    const a = spec.answers[url];
    return { ok: a.status >= 200 && a.status < 300, status: a.status, json: async () => a.body };
  },
  crypto: require('node:crypto').webcrypto, CustomEvent: class {}, AbortController,
  console: { warn() {}, log() {}, error() {}, debug() {} }, setTimeout, clearTimeout,
  notices: { toast, resolve, amend() {}, restate() {},
             has: (key, tag) => toasts.some(x => x.key === key && x.tag === tag) },
  __tracks: spec.tracks || [],
  openHqpDiagnosis() {}, navigate() {}, openHqpSettingsAt() {},
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(playerPath, 'utf8'), ctx);
vm.runInContext([
  cut('  function escapeHtml(s) {', '\n  /* ---------- Now-playing track highlight'),
  cut('  function escapeProfileHtml(s) {', '\n  function statusBadgeHTML'),
  cut('  function statusToast(key) {', "\n  // An event's words:"),
  cut('  // Playback 503 = the configured output', '\n  // Backend-async playback failures ride'),
  cut('  // Backend-async playback failures ride', '\n  // A DSP change that went through a build'),
  cut('  // Surface a queue/play failure as a toast', '\n  // Grey out + disable the phantom track rows'),
  // the queue sheet's tap, as the sheet calls it
  'const __sheet = { tracks: __tracks, ' + cut('    async jumpTo(index) {', '\n    // Pointer-events drag') + ' };',
  'this.__sheet = __sheet;',
].join('\n'), ctx);
(async () => {
  for (const ev of spec.events) {
    if (ev.np) { ctx.window.currentStatus = ev.np; npHandlers.forEach(h => h({ detail: ev.np })); }
    else if (ev.cmd) await ctx.window.playerCmd(ev.cmd);
    else if (ev.seek != null) await ctx.window.playerSeek(ev.seek);
    else if (ev.jump != null) await ctx.__sheet.jumpTo(ev.jump);
  }
  // A toast's first button: Why? where it has one, else its action's label
  const shown = t => ({ key: t.key, kind: t.kind, title: t.title, text: t.text,
                        action: t.why ? 'Why?' : t.action ? t.action.label : null });
  process.stdout.write(JSON.stringify({ calls, toasts: toasts.map(shown),
                                        gone: gone.map(t => ({ ...shown(t), lasting: !!t.lasting })) }));
})().catch(e => { process.stderr.write(String(e && e.stack)); process.exit(1); });
"""


def _ui(events, answers, tracks=None):
    return _ui_run(events, answers, tracks)["toasts"]


def _ui_run(events, answers, tracks=None):
    proc = subprocess.run(
        [NODE, "-e", _SHELL, "--", str(REPO_ROOT / "backend" / "static" / "player.js"),
         str(REPO_ROOT / "backend" / "static" / "app-shell.js")],
        input=json.dumps({"events": events, "answers": answers, "tracks": tracks or []},
                         default=str).encode(),
        capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    return json.loads(proc.stdout)


def test_a_pause_and_a_seek_hqplayer_refused_are_each_said_once_in_its_words(traced, fake, monkeypatch):
    import routers.player as player

    fake.replies["Pause"] = '<Pause result="Error"/>'
    fake.replies["Seek"] = '<Seek result="Error">Not seekable</Seek>'
    monkeypatch.setattr(player, "manager", types.SimpleNamespace(
        ensure_active=lambda: traced, backend=lambda: traced, before_start=_no_look))
    paused = player.pause()
    sought = player.seek(player.SeekRequest(position=60))
    assert paused == {"ok": False, "refusal": "HQPlayer refused Pause"}, paused
    assert sought == {"ok": False, "refusal": "Not seekable"}, sought
    out = {"type": "hqplayer", "label": "Study <HQP>", "attached": True}     # a name of its own: escaped
    np = {"np": {"state": "playing", "output": out}}
    assert _ui([np, {"cmd": "pause"}], {"/api/player/pause": {"status": 200, "body": paused}}) == [
        {"key": "player.refused", "kind": "error", "title": "Study &lt;HQP&gt; did not take the Pause",
         "text": "HQPlayer refused Pause", "action": None}]
    assert _ui([np, {"seek": 60}], {"/api/player/seek": {"status": 200, "body": sought}}) == [
        {"key": "player.refused", "kind": "error", "title": "Study &lt;HQP&gt; did not take the Seek",
         "text": "Not seekable", "action": None}]


@pytest.mark.parametrize("diagnosis_first", [False, True])
def test_a_play_hqplayer_refused_is_said_once_with_its_diagnosis(traced, fake, monkeypatch,
                                                                 diagnosis_first):
    """A Play HQPlayer refuses in its words closes its attempt rejected, which
    the status offers as a diagnosis: one failure, said once in the tab that
    asked, as the route's answer or the diagnosis comes first."""
    import routers.player as player

    fake.replies["Play"] = '<Play result="Error">Empty transport</Play>'
    monkeypatch.setattr(player, "manager", types.SimpleNamespace(
        ensure_active=lambda: traced, backend=lambda: traced, before_start=_no_look))
    answer = player.play()
    a = _closed(timeout=5.0)
    assert answer == {"ok": False, "refusal": "Empty transport", "attempt": a.id}, answer
    assert _wait(lambda: traced._last_closed is a, 5.0)
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=1, track_id="", position=0.0,
                          length=300.0, volume=-3.0)
    d = traced._diagnosis(stopped)
    assert d is not None and d["code"] == "rejected" and d["id"] == a.id and not d["failing"], d
    out = {"type": "hqplayer", "label": "HQPlayer", "attached": True}
    diagnosed = {"np": {"state": "stopped", "output": out, "diagnosis": d}}
    events = [{"np": {"state": "stopped", "output": out}}, {"cmd": "play"}, diagnosed]
    if diagnosis_first:
        events = [events[0], diagnosed, events[1]]
    toasts = _ui(events, {"/api/player/play": {"status": 200, "body": answer}})
    assert len(toasts) == 1 and toasts[0]["action"] == "Why?", toasts


def test_a_failure_said_is_not_said_again_when_its_diagnosis_comes_back(traced, fake, monkeypatch):
    """A refused Play said with its Why?; the status then loses the
    diagnosis — HQPlayer away a while, or another entry played and stopped —
    and gets it back: no new failure, nothing said again."""
    import routers.player as player

    fake.replies["Play"] = '<Play result="Error">Empty transport</Play>'
    monkeypatch.setattr(player, "manager", types.SimpleNamespace(
        ensure_active=lambda: traced, backend=lambda: traced, before_start=_no_look))
    answer = player.play()
    a = _closed(timeout=5.0)
    assert _wait(lambda: traced._last_closed is a, 5.0)
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=1, track_id="", position=0.0,
                          length=300.0, volume=-3.0)
    d = traced._diagnosis(stopped)
    out = {"type": "hqplayer", "label": "HQPlayer", "attached": True}
    diagnosed = {"np": {"state": "stopped", "output": out, "diagnosis": d}}
    run = _ui_run([{"np": {"state": "stopped", "output": out}}, {"cmd": "play"}, diagnosed,
                   {"np": {"state": "stopped", "output": out}}, diagnosed],
                  {"/api/player/play": {"status": 200, "body": answer}})
    # the answer, then the diagnosis taking it over: two asked, none after — and the diagnosis's toast,
    # a lasting one, went with the status that offered it no more
    assert run["calls"] == 2 and run["toasts"] == [], run
    assert [(t["action"], t["lasting"]) for t in run["gone"]] == [("Why?", True)], run


def test_a_tab_opened_after_a_failure_never_says_it(traced, fake, monkeypatch):
    """The tab's first status already carries a diagnosis: it paints the
    tag and says nothing — nor when the status loses it and gets it back."""
    import routers.player as player

    fake.replies["Play"] = '<Play result="Error">Empty transport</Play>'
    monkeypatch.setattr(player, "manager", types.SimpleNamespace(
        ensure_active=lambda: traced, backend=lambda: traced, before_start=_no_look))
    player.play()
    a = _closed(timeout=5.0)
    assert _wait(lambda: traced._last_closed is a, 5.0)
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=1, track_id="", position=0.0,
                          length=300.0, volume=-3.0)
    d = traced._diagnosis(stopped)
    out = {"type": "hqplayer", "label": "HQPlayer", "attached": True}
    diagnosed = {"np": {"state": "stopped", "output": out, "diagnosis": d}}
    run = _ui_run([diagnosed, {"np": {"state": "stopped", "output": out}}, diagnosed], {})
    assert run["calls"] == 0, run


def test_a_failure_met_in_a_failing_run_is_not_said_when_the_run_ends(traced, fake):
    """Three taps HQPlayer refuses, on slots 1, 2 and 1: the first two are
    said with their Why?, the third is the failing run's — its notice
    speaks. HQPlayer then plays slot 2 from its own window and stops: the
    run is over, and the third attempt comes back without `failing` —
    met already, it is no news."""
    fake.replies["SelectTrack"] = '<SelectTrack result="Error">No such track</SelectTrack>'
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=1, track_id="", position=0.0,
                          length=300.0, volume=-3.0)
    seen = []
    for slot in (1, 2, 1):
        assert traced.select(slot) is False
        attempt = traced.refused_attempt()
        assert _wait(lambda: traced._last_closed is not None and traced._last_closed.id == attempt, 5.0)
        seen.append(traced._diagnosis(stopped))
    assert [d["failing"] for d in seen] == [False, False, True], seen
    assert diag.note_playing(2, traced._queue.generation)
    ended = traced._diagnosis(stopped)
    assert ended["id"] == seen[2]["id"] and not ended["failing"], ended
    out = {"type": "hqplayer", "label": "HQPlayer", "attached": True}
    bare = {"np": {"state": "stopped", "output": out}}
    run = _ui_run([bare] + [{"np": {"state": "stopped", "output": out, "diagnosis": d}} for d in seen]
                  + [{"np": {"state": "playing", "output": out}},
                     {"np": {"state": "stopped", "output": out, "diagnosis": ended}}], {})
    # the second's toast took the first's place, and went when the status offered the third's instead
    assert run["calls"] == 2 and run["toasts"] == [], run
    assert [t["action"] for t in run["gone"]] == ["Why?"], run


def test_a_refused_play_whose_diagnosis_came_first_in_a_failing_run_is_said(traced, fake, monkeypatch):
    """The fourth Play HQPlayer refuses in a row: its diagnosis comes first,
    in the failing run — met, not toasted: the run's notice speaks — and
    the person's own answer after it is still said."""
    import routers.player as player

    fake.replies["Play"] = '<Play result="Error">Empty transport</Play>'
    monkeypatch.setattr(player, "manager", types.SimpleNamespace(
        ensure_active=lambda: traced, backend=lambda: traced, before_start=_no_look))
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=1, track_id="", position=0.0,
                          length=300.0, volume=-3.0)
    for _ in range(4):
        answer = player.play()
        assert _wait(lambda: traced._last_closed is not None
                     and traced._last_closed.id == answer["attempt"], 5.0)
    d = traced._diagnosis(stopped)
    assert d["id"] == answer["attempt"] and d["failing"], d
    out = {"type": "hqplayer", "label": "HQPlayer", "attached": True}
    run = _ui_run([{"np": {"state": "stopped", "output": out}},
                   {"np": {"state": "stopped", "output": out, "diagnosis": d}}, {"cmd": "play"}],
                  {"/api/player/play": {"status": 200, "body": answer}})
    assert run["calls"] == 1 and run["toasts"][0]["text"] == "Empty transport", run


@pytest.mark.parametrize("diagnosis_first", [False, True])
def test_a_tap_hqplayer_refused_is_said_once_with_its_why(traced, fake, monkeypatch, diagnosis_first):
    """A queue tap HQPlayer refuses: its answer comes before the attempt's
    diagnosis, which names the tapped track while Now Playing stands on
    another — the one toast keeps the way to Why?."""
    import routers.player as player

    fake.replies["SelectTrack"] = '<SelectTrack result="Error">No such track</SelectTrack>'
    monkeypatch.setattr(player, "manager", types.SimpleNamespace(
        ensure_active=lambda: traced, backend=lambda: traced, before_start=_no_look, active=traced, queue=traced._queue))
    answer = player.jump(player.JumpRequest(index=2, track_id="track-2"))
    assert answer["ok"] is False and answer["refusal"] == "No such track" and answer["attempt"], answer
    assert _wait(lambda: traced._last_closed is not None
                 and traced._last_closed.id == answer["attempt"], 5.0)
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=1, track_id="", position=0.0,
                          length=300.0, volume=-3.0)
    d = traced._diagnosis(stopped)
    assert d is not None and d["id"] == answer["attempt"] and not d["failing"], d
    out = {"type": "hqplayer", "label": "HQPlayer", "attached": True}
    diagnosed = {"np": {"state": "stopped", "output": out, "diagnosis": d}}
    events = [{"np": {"state": "stopped", "output": out}}, {"jump": 2}, diagnosed]
    if diagnosis_first:
        events = [events[0], diagnosed, events[1]]
    toasts = _ui(events, {"/api/player/jump": {"status": 200, "body": answer}},
                 [{"track_id": "track-1"}, {"track_id": "track-2"}])
    assert len(toasts) == 1 and toasts[0]["action"] == "Why?", toasts


def test_a_next_hqplayer_refused_while_it_plays_is_said_in_its_words(fake, output, monkeypatch):
    """HQPlayer plays on after a Next it refused: no diagnosis shows, and the
    answer's toast stands, in HQPlayer's words."""
    import routers.player as player

    mgr, b = output
    monkeypatch.setattr(player, "manager", mgr)
    fake.replies["Next"] = '<Next result="Error">No next track</Next>'
    before = dict(mgr.latest_status)
    answer = player.next_track()
    a = _closed(timeout=5.0)
    assert answer == {"ok": False, "refusal": "No next track", "attempt": a.id}, answer
    assert _wait(lambda: b._last_closed is a, 5.0)
    after = dict(mgr.latest_status)
    assert after["state"] == "playing" and "diagnosis" not in after, after
    toasts = _ui([{"np": before}, {"cmd": "next"}, {"np": after}],
                 {"/api/player/next": {"status": 200, "body": answer}})
    assert [(t["key"], t["text"]) for t in toasts] == [("hqplayer.diagnosis", "No next track")], toasts


def test_a_pause_a_dlna_renderer_failed_is_said_once(monkeypatch):
    """A Pause the renderer fails (a SOAP fault): its words ride the status
    (`error`), and the route's answer carries none — said once."""
    import routers.player as player
    from playback import dlna_backend
    from playback.dlna_backend import DlnaBackend

    mgr = PlaybackManager()
    b = DlnaBackend(emit=mgr._on_backend_status, queue=mgr.queue,
                    renderer={"udn": "uuid:stub", "name": "Kitchen",
                              "location": "http://127.0.0.1:9/desc.xml"})

    class Refusing:
        async def async_call(self, **kwargs):
            raise RuntimeError("UPnP error 701: Transition not available")

    b._dmr = types.SimpleNamespace(_action=lambda service, name: Refusing(), is_subscribed=True,
                                   transport_state=None, volume_level=None)
    b._loop = dlna_backend._ensure_loop()
    mgr._active = b
    monkeypatch.setattr(player, "manager", mgr)
    b._emit_now()
    before = dict(mgr.latest_status)
    answer = player.pause()
    after = dict(mgr.latest_status)
    assert answer == {"ok": False, "refusal": ""}
    assert after["error"] == "'Kitchen' pause failed (UPnP error 701: Transition not available)"
    toasts = _ui([{"np": before}, {"np": after}, {"cmd": "pause"}],
                 {"/api/player/pause": {"status": 200, "body": answer}})
    assert [t["key"] for t in toasts] == ["player.error"], toasts


def test_a_play_the_browser_cannot_start_is_said_once(monkeypatch):
    """The browser output, every slot from the one tapped on in an HQPlayer's
    own library: it skips them and says why on its status — said once. (A
    Next onto such slots was this test until B-471: they are the browser's
    gaps, and Next before them is the queue's end, below.)"""
    import routers.player as player
    import routers.settings as settings_router
    from playback.browser_backend import BrowserBackend

    monkeypatch.setattr(settings_router, "_read", lambda key: None)
    mgr = PlaybackManager()
    mgr.queue.replace(
        [QueueItem(track_id="t1", media_file_id=1,
                   source={"kind": "file", "path": "/music/1.flac", "format": "FLAC"},
                   title="T1", artist="A")]
        + [QueueItem(track_id=f"t{i}", media_file_id=None,
                     source={"kind": "hqp", "path": f"/hqp/{i}.flac", "format": "FLAC",
                             "endpoint": 7},
                     title=f"T{i}", artist="A") for i in (2, 3)])
    b = BrowserBackend(emit=mgr._on_backend_status, queue=mgr.queue)
    mgr._active = b
    b._channel = object()                     # a tab holds the output: the tap claims nothing
    monkeypatch.setattr(b, "_push", lambda directive: None)
    b.resume_at(1)
    monkeypatch.setattr(player, "manager", mgr)
    before = dict(mgr.latest_status)
    assert before.get("at_end") is True                                 # Next drawn off before the gaps
    assert player.next_track() == {"ok": True, "end": True}
    assert [r.get("gap") for r in mgr.playlist()["tracks"]] == [
        None, "held in an HQPlayer's library", "held in an HQPlayer's library"]
    answer = player.jump(player.JumpRequest(index=2))
    after = dict(mgr.latest_status)
    assert answer == {"ok": False, "refusal": "", "index": 2}
    assert "live in the HQPlayer's own library" in after["error"]
    toasts = _ui([{"np": before}, {"np": after}, {"jump": 2}],
                 {"/api/player/jump": {"status": 200, "body": answer}})
    assert [t["key"] for t in toasts] == ["player.error"], toasts


def test_a_next_with_nothing_after_it_is_no_refusal(monkeypatch):
    """The browser output on the queue's last track: Next has nowhere to go —
    taken, nothing started, no words, no toast (B-464: it answered a refusal
    with no words, which the page happened to say nothing of)."""
    import routers.player as player
    from playback.browser_backend import BrowserBackend

    mgr = PlaybackManager()
    mgr.queue.replace([QueueItem(track_id=f"t{i}", media_file_id=i,
                                 source={"kind": "file", "path": f"/music/{i}.flac",
                                         "format": "FLAC"},
                                 title=f"T{i}", artist="A") for i in (1, 2)])
    b = BrowserBackend(emit=mgr._on_backend_status, queue=mgr.queue)
    mgr._active = b
    b.resume_at(2)
    monkeypatch.setattr(player, "manager", mgr)
    sent = []
    monkeypatch.setattr(b, "_push", sent.append)
    answer = player.next_track()
    assert answer == {"ok": True, "end": True} and sent == [] and mgr.latest_status["track_index"] == 2
    assert mgr.latest_status.get("at_end") is True
    assert _ui([{"np": dict(mgr.latest_status)}, {"cmd": "next"}],
               {"/api/player/next": {"status": 200, "body": answer}}) == []


# The transport button of Now Playing and of the mini player, as their own
# status handlers in app-shell.js set its class: `.is-loading` spins it and
# takes no tap (style.css) — the mini player's takes it and does nothing,
# so it never lands on the bar beneath — and a click that comes some other
# way (a key, assistive tech) sends no word from either

_BUTTONS = r"""
const fs = require('node:fs'), vm = require('node:vm');
const shell = fs.readFileSync(process.argv[process.argv.length - 1], 'utf8');
const cut = (from, to, after = '') => {
  const s = shell.indexOf(after), a = shell.indexOf(from, s), b = shell.indexOf(to, a);
  if (s < 0 || a < 0 || b < 0) throw new Error('marker not found: ' + (s < 0 ? after : a < 0 ? from : to));
  return shell.slice(a, b);
};
const button = () => {
  const classes = new Set(), on = {};
  return { classes, on, addEventListener(type, fn) { on[type] = fn; },
           classList: { toggle(c, x) { if (x) classes.add(c); else classes.delete(c); },
                        contains: c => classes.has(c) } };
};
const el = () => ({ hidden: false, textContent: '', dataset: {}, setAttribute() {} });
const npBtn = button(), mpBtn = button();
const np = { excerptBadge: el(), timeCurrent: el(), timeTotal: el(),
             radioBtn: el(),
             playPauseIcon: { setAttribute() {}, closest: () => npBtn },
             _paintProgress() {}, tryFetchDetail() {}, lastTrackKey: 'Song|Artist' };
const mp = { el: el(), title: el(), artist: el(), playPauseIcon: { setAttribute() {}, closest: () => mpBtn },
             lastSongKey: 'Song|Album' };
let toggled = 0;
const ctx = { document: { body: { classList: { add() {}, remove() {} } } },
              window: { togglePlayPause() { toggled += 1; } } };
vm.createContext(ctx);
vm.runInContext([
  cut('  function transportBusy(data) {', '\n  const sheet = {'),
  'this.__np = { ' + cut('    onStatus(data) {', '\n    // One similar path for owned AND preview') + ' };',
  'this.__mp = { ' + cut('    update(data) {', '\n    setCover(detail) {') + ' };',
  'this.__npWire = function () { ' + cut("      this.playPause.addEventListener('click', e => {",
                                         "\n      this._wireScrub();") + ' };',
  'this.__mpWire = function () { ' + cut("      this.playPause.addEventListener('click', e => {",
                                         "\n      this.next.addEventListener('click'",
                                         "getElementById('mpPlayPause')") + ' };',
].join('\n'), ctx);
ctx.__npWire.call({ playPause: npBtn });
ctx.__mpWire.call({ playPause: mpBtn });
const out = [];
for (const status of JSON.parse(fs.readFileSync(0, 'utf8'))) {
  ctx.__np.onStatus.call(np, status);
  ctx.__mp.update.call(mp, status);
  let before = toggled;
  npBtn.on.click({ stopPropagation() {} });
  const npSent = toggled > before;
  before = toggled;
  let kept = false;
  mpBtn.on.click({ stopPropagation() { kept = true; } });
  out.push([npBtn.classes.has('is-loading'), mpBtn.classes.has('is-loading'), npSent, toggled > before, kept]);
}
process.stdout.write(JSON.stringify(out));
"""


def test_the_transport_button_spins_while_a_start_is_in_flight_in_now_playing_and_the_mini_player():
    """HQPlayer's start under way (`starting`, whatever state its Status
    says meanwhile) and a renderer's track change (`loading`) spin both
    buttons; a status without either stops them. A click of either spinning
    button sends nothing, and the mini player's goes no further than the
    button."""
    base = {"song": "Song", "artist": "Artist", "album": "Album", "track_id": "t", "progress_percent": 0,
            "position_formatted": "0:00", "length_formatted": "5:00"}
    statuses = [{**base, "state": "playing", "starting": True},
                {**base, "state": "stopped", "starting": True},
                {**base, "state": "playing"},
                {**base, "state": "loading"},
                {**base, "state": "paused"}]
    proc = subprocess.run([NODE, "-e", _BUTTONS, "--", str(REPO_ROOT / "backend" / "static" / "app-shell.js")],
                          input=json.dumps(statuses).encode(), capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    assert json.loads(proc.stdout) == [[True, True, False, False, True], [True, True, False, False, True],
                                       [False, False, True, True, True], [True, True, False, False, True],
                                       [False, False, True, True, True]]


# Where the queue ends (B-464): each status the stream brings — player.js
# as it runs, Now Playing's and the mini player's status handlers of
# app-shell.js — dims Next by the status's `at_end` alone, and the lock
# screen's Next (the media session of the tab that is the browser output)
# goes with it: no handler there, which hides it, and back after

_NEXT_AT = r"""
const fs = require('node:fs'), vm = require('node:vm');
const [playerPath, shellPath] = process.argv.slice(-2);
const shell = fs.readFileSync(shellPath, 'utf8');
const cut = (from, to) => {
  const a = shell.indexOf(from), b = shell.indexOf(to, a);
  if (a < 0 || b < 0) throw new Error('marker not found: ' + (a < 0 ? from : to));
  return shell.slice(a, b);
};
const el = () => ({ hidden: false, textContent: '', dataset: {}, setAttribute() {} });
const icon = { setAttribute() {}, closest: () => ({ classList: { toggle() {} } }) };
const np = { excerptBadge: el(), timeCurrent: el(), timeTotal: el(), radioBtn: el(), next: { disabled: false },
             prev: { disabled: false }, playPauseIcon: icon, _paintProgress() {}, tryFetchDetail() {},
             lastTrackKey: 'Song|Artist' };
const mp = { el: el(), title: el(), artist: el(), next: { disabled: false }, playPauseIcon: icon,
             lastSongKey: 'Song|Album' };
const handlers = {}, store = {}, painted = [];
let onMessage = null;
const ctx = {
  window: { addEventListener() {}, dispatchEvent() {}, reportPlaybackResult: async () => false,
            sseStream: (url, fn) => { onMessage = fn; return { abort() {} }; } },
  navigator: { mediaSession: { metadata: null, setActionHandler(a, fn) { handlers[a] = fn; } } },
  MediaMetadata: class { constructor(m) { Object.assign(this, m); } },
  document: { readyState: 'complete', visibilityState: 'visible', body: { classList: { add() {}, remove() {} } },
              addEventListener(type, fn) {},
              dispatchEvent(e) { if (e.type === 'np-update') painted.push(e.detail); } },
  fetch: async () => ({ ok: true, status: 200, json: async () => ({ ok: true, tracks: [] }) }),
  sessionStorage: { getItem: k => store[k] || null, setItem: (k, v) => { store[k] = v; } },
  crypto: require('node:crypto').webcrypto, AbortController,
  CustomEvent: class { constructor(type, o) { this.type = type; this.detail = o && o.detail; } },
  console: { warn() {}, log() {}, error() {}, debug() {} }, setTimeout, clearTimeout,
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(playerPath, 'utf8'), ctx);
vm.runInContext([
  cut('  function transportBusy(data) {', '\n  const sheet = {'),
  'this.__np = { ' + cut('    onStatus(data) {', '\n    // One similar path for owned AND preview') + ' };',
  'this.__mp = { ' + cut('    update(data) {', '\n    setCover(detail) {') + ' };',
].join('\n'), ctx);
ctx.window.browserRenderer.ctrl = {};             // this tab is the browser output (active)
ctx.window.browserRenderer._mediaSession({ title: 'Song' });
const out = [];
(async () => {
  for (const status of JSON.parse(fs.readFileSync(0, 'utf8'))) {
    onMessage({ data: JSON.stringify({ t: 'status', d: status }) });
    await new Promise(r => setTimeout(r, 20));
    const said = painted[painted.length - 1];
    ctx.__np.onStatus.call(np, said);
    ctx.__mp.update.call(mp, said);
    out.push([np.next.disabled, mp.next.disabled, typeof handlers.nexttrack, np.prev.disabled,
              typeof handlers.previoustrack]);
  }
  process.stdout.write(JSON.stringify(out));
})().catch(e => { process.stderr.write(String(e && e.stack)); process.exit(1); });
"""


def test_next_is_dimmed_and_off_the_lock_screen_where_the_status_says_the_queue_ends():
    """B-464, the owner's word: Next dimmed on the last track, and the lock
    screen's and the headphones' Next gone there — both from the status's
    `at_end`, the output's own judgement, never a count of the page's;
    back as soon as a status says a track follows (one added after it, or
    radio, which the status folds in). Previous stays: on the first track
    it restarts the track."""
    base = {"song": "Song", "artist": "Artist", "album": "Album", "track_id": "t", "state": "playing",
            "progress_percent": 0, "position_formatted": "0:10", "length_formatted": "5:00"}
    statuses = [{**base, "track_index": 2, "at_end": False},
                {**base, "track_index": 3, "at_end": True},
                {**base, "track_index": 3, "at_end": False},       # a track added after it
                {**base, "track_index": 4, "at_end": True},
                {**base, "track_index": 1, "at_end": False}]
    proc = subprocess.run([NODE, "-e", _NEXT_AT, "--", str(REPO_ROOT / "backend" / "static" / "player.js"),
                           str(REPO_ROOT / "backend" / "static" / "app-shell.js")],
                          input=json.dumps(statuses).encode(), capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    on, off = [False, False, "function", False, "function"], [True, True, "object", False, "function"]
    assert json.loads(proc.stdout) == [on, off, on, off, on]


# Another app holding the output (`source` external): what plays is none of
# the queue's, so the transport offers Play — the toggle sends play, and the
# button of Now Playing and of the mini player draws the play triangle —
# while its line says what Play does first, then whose the output is

_TOGGLE = r"""
const fs = require('node:fs'), vm = require('node:vm');
const sent = [], store = {};
let onMessage = null;
const window = {
  addEventListener() {}, dispatchEvent() {}, reportPlaybackResult: async () => false,
  sseStream: (url, fn) => { onMessage = fn; return { abort() {} }; },
};
vm.runInNewContext(fs.readFileSync(process.argv[process.argv.length - 1], 'utf8'), {
  window, crypto: require('node:crypto').webcrypto, CustomEvent: class {}, AbortController,
  document: { readyState: 'complete', visibilityState: 'visible', addEventListener() {}, dispatchEvent() {} },
  fetch: async (url) => { sent.push(url); return { ok: true, status: 200, json: async () => ({ ok: true, tracks: [] }) }; },
  sessionStorage: { getItem: k => store[k] || null, setItem: (k, v) => { store[k] = v; } },
  console: { warn() {}, log() {}, error() {} }, setTimeout, clearTimeout,
});
(async () => {
  const out = [];
  for (const status of JSON.parse(fs.readFileSync(0, 'utf8'))) {
    onMessage({ data: JSON.stringify({ t: 'status', d: status }) });
    await new Promise(r => setTimeout(r, 30));
    sent.length = 0;
    await window.togglePlayPause();
    out.push(sent.filter(u => !u.startsWith('/api/player/playlist')));
  }
  process.stdout.write(JSON.stringify(out));
})().catch(e => { process.stderr.write(String(e && e.stack)); process.exit(1); });
"""

_ICONS = r"""
const fs = require('node:fs'), vm = require('node:vm');
const shell = fs.readFileSync(process.argv[process.argv.length - 1], 'utf8');
const cut = (from, to) => {
  const a = shell.indexOf(from), b = shell.indexOf(to, a);
  if (a < 0 || b < 0) throw new Error('marker not found: ' + (a < 0 ? from : to));
  return shell.slice(a, b);
};
const drawn = { np: null, mp: null };
const icon = key => ({ setAttribute(k, v) { if (k === 'd') drawn[key] = v; },
                       closest: () => ({ classList: { toggle() {} } }) });
const el = () => ({ hidden: false, textContent: '', dataset: {}, setAttribute() {} });
const painted = [];
const np = { excerptBadge: el(), timeCurrent: el(), timeTotal: el(),
             radioBtn: el(),
             playPauseIcon: icon('np'), _paintProgress(pct) { painted.push(pct); }, tryFetchDetail() {},
             lastTrackKey: 'Song|Artist' };
const mp = { el: el(), title: el(), artist: el(), playPauseIcon: icon('mp'), lastSongKey: 'Song|Album' };
const ctx = { document: { body: { classList: { add() {}, remove() {} } } }, window: {} };
vm.createContext(ctx);
vm.runInContext([
  cut('  function transportBusy(data) {', '\n  const sheet = {'),
  'this.__np = { ' + cut('    onStatus(data) {', '\n    // One similar path for owned AND preview') + ' };',
  'this.__mp = { ' + cut('    update(data) {', '\n    setCover(detail) {') + ' };',
].join('\n'), ctx);
const out = [];
for (const status of JSON.parse(fs.readFileSync(0, 'utf8'))) {
  ctx.__np.onStatus.call(np, status);
  ctx.__mp.update.call(mp, status);
  out.push([drawn.np.startsWith('M9 5v20'), drawn.mp.startsWith('M8 5v14'),
            np.timeCurrent.textContent, np.timeTotal.textContent, painted[painted.length - 1]]);
}
process.stdout.write(JSON.stringify(out));
"""


def test_the_transport_offers_play_while_another_app_holds_the_output():
    """Another app plays through the output — with the spot its takeover
    left (stopped) or without one (its own state, playing): the toggle sends
    play, never pause, and both buttons draw Play. Now Playing shows the
    player alone: paused at the spot, the bar at the spot's second with the
    track's length — no word of the other app (its toast said it; ROON-COEX
    §12.7). The node's own playback keeps Pause."""
    base = {"song": "Song", "artist": "Artist", "album": "Album", "track_id": "t", "progress_percent": 0,
            "position_formatted": "0:00", "length_formatted": "5:00",
            "output": {"type": "hqplayer", "label": "HQPlayer Desktop", "attached": True}}
    statuses = [{**base, "state": "playing", "source": "external"},
                {**base, "state": "stopped", "source": "external", "resume": {"index": 2, "position": 83},
                 "position_formatted": "1:23", "progress_percent": 27.7,
                 "output_event": {"id": 5, "kind": "took"},
                 "diagnosis": {"id": 7, "code": "other_refused", "title": "HQPlayer refused the other app's track",
                               "next": "", "track_id": None, "failing": False}},
                {**base, "state": "playing"}]
    proc = subprocess.run([NODE, "-e", _TOGGLE, "--", str(REPO_ROOT / "backend" / "static" / "player.js")],
                          input=json.dumps(statuses).encode(), capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    assert json.loads(proc.stdout) == [["/api/player/play"], ["/api/player/play"], ["/api/player/pause"]]
    proc = subprocess.run([NODE, "-e", _ICONS, "--", str(REPO_ROOT / "backend" / "static" / "app-shell.js")],
                          input=json.dumps(statuses).encode(), capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    assert json.loads(proc.stdout) == [[True, True, "0:00", "5:00", 0], [True, True, "1:23", "5:00", 27.7],
                                       [False, False, "0:00", "5:00", 0]]


def test_a_renderer_attached_again_spins_its_transport():
    """N-20: while the play gate — or a scan that found the renderer
    elsewhere — attaches the renderer again where it answers now, both
    transport buttons spin and take no tap: a press waiting on it is seen as
    one in flight. The phone stood silent for 9 s, and the person picked it
    again (2026-11-01). That it connects is said by a toast while it lasts
    (tests/test_output_events_js.py), never beside the track."""
    base = {"song": "Song", "artist": "Artist", "album": "Album", "track_id": "t", "progress_percent": 0,
            "position_formatted": "6:45", "length_formatted": "7:22",
            "output": {"type": "dlna", "label": "Sautium Player", "attached": True}}
    statuses = [{**base, "state": "stopped", "connecting": "Sautium Player"},
                {**base, "state": "paused", "connecting": "Sautium Player"},
                {**base, "state": "paused"}]
    proc = subprocess.run([NODE, "-e", _BUTTONS, "--", str(REPO_ROOT / "backend" / "static" / "app-shell.js")],
                          input=json.dumps(statuses).encode(), capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    assert json.loads(proc.stdout) == [[True, True, False, False, True], [True, True, False, False, True],
                                       [False, False, True, True, True]]


_SHEET = r"""
const fs = require('node:fs'), vm = require('node:vm');
const shell = fs.readFileSync(process.argv[process.argv.length - 1], 'utf8');
const cut = (from, to) => {
  const a = shell.indexOf(from), b = shell.indexOf(to, a);
  if (a < 0 || b < 0) throw new Error('marker not found: ' + (a < 0 ? from : to));
  return shell.slice(a, b);
};
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const ctx = { escapeHtml: esc };
vm.createContext(ctx);
vm.runInContext(cut('  const HQP_INTENTS = {', '\n  function hqpLogHtml(log) {') + '\nthis.__trace = hqpTraceHtml;', ctx);
process.stdout.write(JSON.stringify(ctx.__trace(JSON.parse(fs.readFileSync(0, 'utf8')))));
"""


def test_j_the_sheet_of_another_apps_track_names_its_uri_and_says_sautium_sent_nothing():
    """Round 1's L6 as built: the sheet of another app's refused track names that track's URI and says Sautium sent
    nothing for it — never "Nothing reached HQPlayer" nor the media server's empty list, one of the node's plays'."""
    uri = "http://127.0.0.1:30000/0a/stream.raw"
    log = {"lines": ["& 2026/11/02 18:00:00 No suitable output rate for 96000, stop"], "cause": None}
    log["cause"] = diag.classify(log["lines"])
    att = diag.record_other_refused(uri, log, diag.other_reason(log))
    proc = subprocess.run([NODE, "-e", _SHEET, "--", str(REPO_ROOT / "backend" / "static" / "app-shell.js")],
                          input=json.dumps(diag.public(att, redact=False)).encode(), capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    html = json.loads(proc.stdout)
    assert "Another app handed HQPlayer this track; Sautium sent nothing for it." in html
    assert uri in html and "Another app&#39;s track" in html
    assert "Nothing reached HQPlayer" not in html and "media server saw" not in html



def test_the_old_channel_of_a_tab_that_opened_a_new_one_lets_nothing_go(monkeypatch):
    """B-81: a renderer tab that reconnects after a drop opens its command
    channel again before the node learns the old socket is gone; the old
    stream's end, later, detaches nothing — the new channel keeps the output
    and its directives. The end of the channel that holds it still does."""
    import asyncio
    import time

    from playback import browser_backend
    from playback.browser_backend import BrowserBackend

    monkeypatch.setattr(browser_backend, "_DISCONNECT_GRACE_S", 0.05)
    mgr = PlaybackManager()
    mgr.queue.replace([QueueItem(track_id="t1", media_file_id=1,
                                 source={"kind": "file", "path": "/music/1.flac", "format": "FLAC"},
                                 title="T1", artist="A")])
    b = BrowserBackend(emit=mgr._on_backend_status, queue=mgr.queue)
    loop = asyncio.new_event_loop()
    old, new = asyncio.Queue(), asyncio.Queue()
    b.attach_tab("tab-1", old, loop)
    b.attach_tab("tab-1", new, loop)
    b.detach_tab("tab-1", old)
    time.sleep(0.2)
    assert b._channel is new
    b.detach_tab("tab-1", new)
    time.sleep(0.2)
    assert b._channel is None
    loop.close()


# Now Playing's track drawn whole, once (B-478's low): the sheet's status
# handler and its detail ask, as app-shell.js has them, on elements that keep
# what is written; the detail's fetch answered when the test says

_ONE_RENDER = r"""
const fs = require('node:fs'), vm = require('node:vm');
const shell = fs.readFileSync(process.argv[process.argv.length - 1], 'utf8');
const cut = (from, to) => {
  const a = shell.indexOf(from), b = shell.indexOf(to, a);
  if (a < 0 || b < 0) throw new Error('marker not found: ' + (a < 0 ? from : to));
  return shell.slice(a, b);
};
const el = () => ({ hidden: false, textContent: '', innerHTML: '', className: '', style: { setProperty() {} },
                    classList: { add() {}, toggle() {} }, setAttribute() {},
                    closest: () => ({ classList: { toggle() {} } }) });
let answer = null;
const ctx = {
  console: { warn() {} }, window: { currentStatus: null }, document: { dispatchEvent() {} },
  CustomEvent: class { constructor(type, o) { this.type = type; this.detail = o && o.detail; } },
  URLSearchParams,
  fetch: url => url.includes('/similar/') ? Promise.resolve({ ok: false })
    : new Promise(r => { answer = r; }),
  paintCoverImg() {}, coverPlaceholderColors: () => ({ bg1: '', bg2: '' }), qualityBadgeHTML: q => q,
  escapeHtml: s => s, energyLevelFromDb: () => 0, energyLevelFromRaw: () => 0, transportBusy: () => false,
  followPlaces() {},
};
vm.createContext(ctx);
vm.runInContext('this.__np = { ' + cut('    onStatus(data) {', '\n    renderSimilar(tracks) {') + ' };', ctx);
const np = Object.assign(Object.create(ctx.__np), {
  title: el(), artist: el(), albumText: el(), year: el(), qBadge: el(), keyPill: el(), bpm: el(), bpmNum: el(),
  energy: el(), energyDots: el(), coverImg: el(), coverFallback: el(), excerptBadge: el(), timeCurrent: el(),
  timeTotal: el(), radioBtn: el(), next: { disabled: false }, playPauseIcon: el(), _paintProgress() {},
  lastTrackKey: null, _identity: null, _detailKey: null, _inflightKey: null, _wordsFor: null, lastDetail: null,
});
const shown = () => [np.title.textContent, np.keyPill.hidden ? null : np.keyPill.innerHTML,
                     np.bpm.hidden ? null : np.bpmNum.textContent, np.year.textContent];
const settle = async () => { for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r)); };
const status = (song, more) => ({ state: 'playing', song, artist: 'Artist', album: 'Album',
                                  position_formatted: '0:01', length_formatted: '5:00', ...more });
const out = [];
(async () => {
  np.onStatus(status('One', { media_file_id: 1 }));
  answer({ ok: true, json: async () => ({ title: 'One', primary_artist: { name: 'Artist' }, key: 'F',
                                          mode: 'minor', bpm: 120, year: 1999, quality: 'lossless' }) });
  await settle();
  out.push(shown());
  np.onStatus(status('Two', { media_file_id: 2 }));
  out.push(shown());                                  // its detail still on its way
  answer({ ok: true, json: async () => ({ title: 'Two', primary_artist: { name: 'Artist' }, key: 'A',
                                          mode: 'major', bpm: 90, year: 2005, quality: 'hi-res' }) });
  await settle();
  out.push(shown());
  np.onStatus(status('Four', { preview: true }));     // a stream's tick naming no track yet
  out.push(shown());
  np.onStatus(status('Three', { media_file_id: 3 }));
  answer({ ok: false });                              // no detail: the status's own words
  await settle();
  out.push(shown());
  np.onStatus(status('Other', { artist: 'Another app' }));   // names no track to ask of
  out.push(shown());
  process.stdout.write(JSON.stringify(out));
})().catch(e => { process.stderr.write(String(e && e.stack)); process.exit(1); });
"""


def test_now_playing_draws_a_new_track_whole_once_its_detail_lands():
    """B-478's low: Now Playing drew a new track's title from the status a
    beat before its key, BPM and year — the new title over the last track's
    badges. The track is drawn whole, once its detail lands, the one before
    standing whole until then, and through a stream's tick that names no
    track yet; a detail that does not come, or a status that names no track
    to ask it of, draws the status's own words with no track's badges."""
    proc = subprocess.run([NODE, "-e", _ONE_RENDER, "--", str(REPO_ROOT / "backend" / "static" / "app-shell.js")],
                          capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    assert json.loads(proc.stdout) == [
        ["One", 'F <span class="np-key-mode">min</span>', "120", "· 1999"],
        ["One", 'F <span class="np-key-mode">min</span>', "120", "· 1999"],
        ["Two", 'A <span class="np-key-mode">maj</span>', "90", "· 2005"],
        ["Two", 'A <span class="np-key-mode">maj</span>', "90", "· 2005"],
        ["Three", None, None, ""],
        ["Other", None, None, ""]]
