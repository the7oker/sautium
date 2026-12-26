"""The tab that is the audio output ("This device"), under Node: the page's
auth.js and player.js run as written, over an <audio> that keeps the rules the
page relies on and a node that goes away and comes back. What sounds is the
tab's own: its Pause, its Play and its Seek take effect at the tap whatever the
node says or does not (B-552, the owner's smoke of 0.3.17). The node's side is
tests/test_browser_output.py. Skipped where Node is not."""

import json
import shutil
import subprocess
from urllib.parse import parse_qs, urlparse

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

STATIC = REPO_ROOT / "backend" / "static"

_PAGE = r"""
'use strict';
const fs = require('node:fs'), vm = require('node:vm');
const [shellPath, shaPath, authPath, playerPath, scenario] = process.argv.slice(-5);
const shell = fs.readFileSync(shellPath, 'utf8');
const coverUrl = vm.runInNewContext('const window = {};' + shell.slice(shell.indexOf('  const CAA_FRONT = '),
  shell.indexOf('  // The covers to try for an item')) + '; coverUrl');
const ORIGIN = 'http://node.test:8800';
const sleep = ms => new Promise(r => setTimeout(r, ms));
const t0 = Date.now(), now = () => Date.now() - t0;

// -- the node: a status, one events stream, one renderer channel -------------
const TRACK = { state: 'playing', track_index: 2, song: 'Two', artist: 'A', album: 'L', position: 40, length: 200,
                position_formatted: '00:40', length_formatted: '03:20', progress_percent: 20, playlist_version: 1,
                output: { type: 'browser', attached: true, renderer_attached: true } };
const NEWBORN = { state: 'stopped', track_index: 0, song: '', artist: '', position: 0, length: 0, playlist_version: 1,
                  output: { type: 'browser', attached: true, renderer_attached: false } };
const node = { up: true, status: TRACK, turnsAway: false, clockOff: false, hangs: false, slow: 2, event: null };
const log = [];
const live = new Set(), enc = new TextEncoder();
function stream(kind, signal) {
  const conn = { kind };
  const body = new ReadableStream({ start(c) { conn.c = c; } });
  live.add(conn);
  conn.say = obj => conn.c.enqueue(enc.encode('data: ' + JSON.stringify(obj) + '\n\n'));
  if (kind === 'events') { conn.say({ t: 'hello' }); conn.say({ t: 'status', d: node.status }); }
  signal && signal.addEventListener('abort', () => {
    live.delete(conn);
    try { conn.c.error(new DOMException('aborted', 'AbortError')); } catch (_) {}
  });
  return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}
const push = d => { node.status = d; for (const c of live) if (c.kind === 'events') c.say({ t: 'status', d }); };
const tell = d => { for (const c of live) if (c.kind === 'channel') c.say(d); };
const crash = () => { node.up = false; for (const c of [...live]) { live.delete(c); c.c.error(new TypeError('network error')); } };
async function network(input, init = {}) {
  const url = new URL(String(input && input.url || input), ORIGIN);
  const entry = { t: now(), path: url.pathname, query: url.search, up: node.up,
                  body: init.body ? JSON.parse(init.body) : null };
  log.push(entry);
  await sleep(node.slow);
  if (init.signal && init.signal.aborted) throw new DOMException('aborted', 'AbortError');
  if (!node.up) throw new TypeError('Failed to fetch');
  if (node.hangs) return new Promise(() => {});         // no answer, no error: a phone out of its Wi-Fi
  // The door of a node whose clock and this device's are too far apart
  if (node.clockOff) return new Response('{}', { status: 401, headers: { 'X-Sautium-Auth-Error': 'stale-ts' } });
  if (node.turnsAway && /events$|channel$/.test(url.pathname)) return new Response('', { status: 503 });
  if (url.pathname === '/api/events') return stream('events', init.signal);
  if (url.pathname === '/api/player/browser/channel') return stream('channel', init.signal);
  if (url.pathname === '/api/player/playlist') {
    return Response.json({ tracks: ['One', 'Two', 'Three'].map((title, i) => (
      { index: i + 1, id: i + 1, track_id: 't' + (i + 1), title, artist: 'A', album: 'L', duration_seconds: 200 })) });
  }
  if (node.event && url.pathname === '/api/player/browser/event') {
    const answer = node.event(entry.body);
    if (answer) return Response.json({ ok: true, ...answer });
  }
  return Response.json({ ok: true });
}

// -- the element: what the page relies on of a real one ----------------------
// A stream still to come: the element's request for it is held until `arrives`, or answered with nothing by `fails`
const held = new Map(), asked = [];
const arrives = url => { const go = held.get(url); held.delete(url); go(true); };
const fails = url => { const go = held.get(url); held.delete(url); go(false); };
class Audio extends EventTarget {
  constructor() { super(); this._src = ''; this.paused = true; this.ended = false; this.error = null;
                  this.duration = NaN; this.currentTime = 0; this.readyState = 0; this.volume = 1; }
  get src() { return this._src; }
  set src(v) {                         // the load algorithm: silent, `paused` set, a pending play() aborted
    this._src = String(v); this.paused = true; this.ended = false; this.error = null;
    this.currentTime = 0; this.duration = NaN; this.readyState = 0; this._gen = (this._gen || 0) + 1;
    const gen = this._gen;
    setTimeout(() => { if (gen === this._gen) this.dispatchEvent(new Event('timeupdate')); }, 0);     // the reset
    asked.push(this._src);
    this._data = this._src.includes('/queued/') ? new Promise(r => held.set(this._src, r)) : sleep(1).then(() => true);
    this._data.then(came => {
      if (gen !== this._gen) return;
      if (came) { this.duration = 200; this.readyState = 4; this.dispatchEvent(new Event('loadedmetadata')); }
      else { this.error = { code: 4 }; this.dispatchEvent(new Event('error')); }
    });
  }
  removeAttribute() { this._src = ''; }
  load() { this.paused = true; this._gen += 1; }
  play() {
    if (this.error) return Promise.reject(new DOMException('no source', 'NotSupportedError'));
    this.paused = false; this.ended = false;
    const gen = this._gen;
    return new Promise((res, rej) => this._data.then(came => setTimeout(() => {
      if (!came) return rej(new DOMException('no source', 'NotSupportedError'));
      if (gen === this._gen && !this.paused) this.dispatchEvent(new Event('playing'));
      res();
    }, 3)));
  }
  pause() {                            // a load drops the events still queued
    if (this.paused) return;
    this.paused = true;
    const gen = this._gen;
    setTimeout(() => { if (gen === this._gen) this.dispatchEvent(new Event('pause')); }, 0);
  }
  runTo(s) { this.currentTime = s; if (!this.paused) this.dispatchEvent(new Event('timeupdate')); }
  finish() { this.currentTime = this.duration; this.paused = true; this.ended = true;
             this.dispatchEvent(new Event('pause')); this.dispatchEvent(new Event('ended')); }
}

// -- the page ----------------------------------------------------------------
const winEvents = new EventTarget(), docEvents = new EventTarget();
const session = new Map(), local = new Map([['sautium.device_token', 'page token']]);
const store = m => ({ getItem: k => m.get(k) ?? null, setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k) });
const painted = [], toasts = [], links = [], keys = {};
let audio = null, reloads = 0, reached = 0;
const document = {
  readyState: 'complete', hidden: false, visibilityState: 'visible', getElementById: () => null,
  addEventListener: (...a) => docEvents.addEventListener(...a),
  removeEventListener: (...a) => docEvents.removeEventListener(...a),
  dispatchEvent: e => docEvents.dispatchEvent(e),
};
const g = {
  fetch: network, document,
  addEventListener: (...a) => winEvents.addEventListener(...a),
  removeEventListener: (...a) => winEvents.removeEventListener(...a),
  dispatchEvent: e => winEvents.dispatchEvent(e),
  localStorage: store(local), sessionStorage: store(session),
  location: { origin: ORIGIN, hash: '', pathname: '/', search: '', reload() { reloads += 1; } },
  history: { replaceState() {} }, crypto: globalThis.crypto, Headers, URL, URLSearchParams,
  Request: class extends Request { constructor(i, o) { super(new URL(String(i), ORIGIN), o); } },
  Response, TextEncoder, TextDecoder, CustomEvent, Event, DOMException, AbortController,
  Audio: class extends Audio { constructor() { super(); audio = this; } },
  MediaMetadata: class { constructor(m) { Object.assign(this, m); } },
  navigator: { mediaSession: { setActionHandler: (k, fn) => { keys[k] = fn; } } },
  setTimeout, clearTimeout, Promise, coverUrl, Sautium: {}, __SAUTIUM_BUILD: 1,
  console: { log() {}, debug() {}, warn() {}, error() {} },
  reportPlaybackResult: async (resp, body, word) => { toasts.push([word, resp ? resp.status : null]); return false; },
};
g.window = g;
vm.createContext(g);
docEvents.addEventListener('np-update', e => painted.push(
  [e.detail.state, e.detail.track_index, e.detail.song, Math.round(e.detail.position), e.detail.event_floor]));
winEvents.addEventListener('sautium:link', e => links.push(e.detail.up));
winEvents.addEventListener('sautium:reached', () => { reached += 1; });
for (const p of [shaPath, authPath, playerPath]) {
  vm.runInContext(fs.readFileSync(p, 'utf8')
    .replace('DISCONNECT_GRACE_MS = 10000', 'DISCONNECT_GRACE_MS = 250'), g);
}
const since = (t, path) => log.filter(r => r.t >= t && r.path === path);
const posted = t => since(t, '/api/player/browser/event').map(r => [r.body.event, r.body.queue_index, Math.round(r.body.position)]);
const words = t => since(t, '/api/player/browser/event').map(r => [r.body.event, r.body.said]);
const shown = () => (painted[painted.length - 1] || [null]).slice(0, 4);
const entry = n => ({ queue_index: n, url: '/m/' + n, media: 'f' + n, meta: { title: 'T' + n } });
const toCome = n => ({ queue_index: n, url: '/m/queued/t' + n, media: 'qt' + n, coming: true, meta: { title: 'T' + n } });
const LOADING = { ...TRACK, state: 'loading', track_index: 3, song: 'Three', position: 0 };

const out = {};
const scenarios = {
  // The lock screen's picture, of a list that may be hours old
  async lock_screen() {
    let epoch = 8;
    const art = async meta => {
      epoch += 1;
      tell({ cmd: 'load', url: '/m/2', play: true, position: 0, queue_index: 2, media: 'f2', epoch, meta, queue: [] });
      await sleep(20);
      return g.navigator.mediaSession.metadata.artwork.map(a => [a.src, a.type || null]);
    };
    out.file = await art({ media_file_id: 7, cover_id: 'gone', cover_url: null });
    out.held = await art({ media_file_id: null, cover_id: 'album', cover_url: null });
    out.streamed = await art({ media_file_id: null, cover_id: null, cover_url: 'https://img.test/a.jpg' });
    out.none = await art({ title: 'T' });
  },
  // The owner's smoke: the node crashes under a playing tab, Pause, then Play
  async outage() {
    crash(); await sleep(20);
    let t = now();
    g.togglePlayPause(); out.at_the_tap = audio.paused;
    await sleep(30);
    out.shown = shown(); out.asked = since(t, '/api/player/pause').length;
    t = now();
    g.togglePlayPause(); await sleep(30);
    out.again = [audio.paused, Math.round(audio.currentTime), shown()[0], since(t, '/api/player/play').length];
    keys.pause(); await sleep(30);
    out.key = [audio.paused, shown()[0]];
    g.playerSeek(90); await sleep(20);
    out.sought = [audio.currentTime, shown()[3], since(0, '/api/player/seek').length];
    out.toasts = toasts;
  },
  // Past the grace the page says the link is down, and the tab keeps its player and plays on by its own list
  async long_outage() {
    crash(); await sleep(400);
    out.links = links; out.shown = shown();
    audio.finish(); await sleep(30);
    out.next = shown();
    g.togglePlayPause(); await sleep(20);
    out.paused = [audio.paused, shown()];
    out.disconnected = painted.filter(p => p[0] === 'disconnected').length;
    // what it streams breaks off, and no bytes of it are held here
    g.browserRenderer._clearBlobs();
    g.togglePlayPause(); await sleep(20);
    out.on = shown()[0];
    audio.error = { code: 2 }; audio.dispatchEvent(new Event('error')); await sleep(20);
    out.broken = shown()[0];
    out.toasts = toasts;
  },
  // The node is back with its clock not set yet: it answers, and refuses every request of the page
  async clocks() {
    const clocks = [];
    g.addEventListener('sautium:clocks', () => clocks.push(!!g.Sautium.auth.clocksApart()));
    crash(); await sleep(400);
    out.away = [...links];
    node.up = true; node.clockOff = true;
    await sleep(900);                        // the stream's next try, a second after the first
    out.refused = [[...links], [...clocks]];
    g.togglePlayPause(); await sleep(30);
    out.paused = [audio.paused, shown()[0]];
    await sleep(400);                        // the grace over again: the stream is still refused
    out.later = [...links];
    node.clockOff = false;
    const t = now();
    g.togglePlayPause(); await sleep(60);    // the first request it takes
    out.taken = [[...links], [...clocks], since(t, '/api/events').length, shown()[0]];
    await sleep(400);
    out.stays = [...links];
    out.toasts = toasts;
  },
  // The clocks part under a stream already open: it runs on, and the page, idle, asks for nothing
  async clocks_idle() {
    const word = () => !!g.Sautium.auth.clocksApart(), focus = () => g.dispatchEvent(new Event('focus'));
    const refused = async () => { node.clockOff = true; await g.fetch('/api/settings/sync').catch(() => {}); return word(); };
    let t = now();
    focus(); await sleep(20);
    out.clocksRight = since(t, '/api/player/status').length;
    out.begins = await refused();
    t = now();
    focus(); await sleep(20);
    out.stillOff = [word(), since(t, '/api/player/status').length];     // the read, signed again once
    node.clockOff = false;
    await sleep(400);
    out.idle = word();
    t = now();
    focus(); await sleep(20);
    out.focus = [word(), since(t, '/api/player/status').length, since(t, '/api/events').length];
    await refused(); node.clockOff = false;
    t = now();
    document.visibilityState = 'hidden'; document.hidden = true; docEvents.dispatchEvent(new Event('visibilitychange'));
    document.visibilityState = 'visible'; document.hidden = false; docEvents.dispatchEvent(new Event('visibilitychange'));
    await sleep(60);
    out.shown = [word(), since(t, '/api/player/status').length, since(t, '/api/events').length];
    out.links = links;
  },
  // The node is back and knows no tab: it says "stopped", at no slot, until the channel opens. The channel's
  // wait would last seconds more: the answer to the next event ends it
  async back() {
    crash(); await sleep(1500);              // one try failed: the next is 2 s after it
    node.up = true; node.status = { ...NEWBORN, event_floor: 555 };
    const t = now();
    audio.runTo(47); await sleep(60);
    out.floor = painted.some(p => p[4] === 555);
    out.channel = since(t, '/api/player/browser/channel').map(r => [r.t - t, r.query]);
    out.events = since(t, '/api/events').length;
    out.shown = shown(); out.flicker = painted.filter(p => p[0] !== 'playing').length;
    const t2 = now();
    g.togglePlayPause(); await sleep(30);
    out.paused = [audio.paused, shown()[0]];
    out.sent = [since(t2, '/api/player/pause').length, since(t2, '/api/player/play').length];
    out.posted = posted(t2);
  },
  // Back, and it turns both streams away: each answer is no news to the other
  async turned_away() {
    crash(); await sleep(1100);
    node.up = true; node.turnsAway = true;
    const t = now();
    audio.runTo(47); await sleep(600);
    out.tries = since(t, '/api/events').length + since(t, '/api/player/browser/channel').length;
    out.reached = reached;
    const let_go = new AbortController();           // the page's own abort is no outage
    g.fetch('/api/player/playlist', { signal: let_go.signal }).catch(() => {});
    let_go.abort(); await sleep(10);
    await g.fetch('/api/player/playlist'); out.after_abort = reached;
  },
  // Paused here while the node was away: what it hears as it returns
  async paused_then_back() {
    crash(); await sleep(20);
    g.togglePlayPause(); await sleep(1100);
    node.up = true; node.status = NEWBORN;
    await sleep(2300);
    out.channel = since(0, '/api/player/browser/channel').filter(r => r.up).slice(-1).map(r => r.query);
    out.sounds = !audio.paused; out.shown = shown();
  },
  // The node stands: nothing is asked of it, and a status of the second before does not flip the button back
  async ordinary() {
    const t = now();
    g.togglePlayPause(); out.at_the_tap = audio.paused; await sleep(20);
    out.shown = shown()[0]; out.posted = posted(t);
    out.seq = since(0, '/api/player/browser/event').map(r => r.body.seq || 0);
    push({ ...TRACK, position: 41 }); await sleep(20);
    out.late = shown()[0];
    push({ ...TRACK, state: 'paused', position: 40 }); await sleep(20);
    out.asked = since(t, '/api/player/pause').length;
    g.togglePlayPause(); await sleep(20);
    out.resumed = [audio.paused, since(t, '/api/player/play').length];
    out.toasts = toasts;
  },
  // Another page's Pause and Seek, on the channel; then its Next: the slot it goes to is the node's word
  async told() {
    tell({ cmd: 'pause' }); await sleep(20);
    out.paused = [audio.paused, shown()[0]];
    push({ ...TRACK, state: 'playing', track_index: 3, song: 'Three', position: 0 }); await sleep(20);
    out.next = shown();
  },
  // A start waits for its stream at the node while this tab sounds: the lock screen's Pause stops both
  async waiting() {
    tell({ cmd: 'waits', id: 11 });
    push({ ...TRACK, state: 'loading', track_index: 3, song: 'Three', position: 0 }); await sleep(20);
    out.shown = shown();
    let t = now();
    keys.pause(); await sleep(20);
    out.paused = audio.paused; out.words = words(t); out.asked = since(t, '/api/player/pause').length;
    // the link goes before the node has said the start is dropped: the claim says it again, of that very start
    crash(); node.up = true; await sleep(1100);
    out.claim = since(t, '/api/player/browser/channel').map(r => r.query);
    // a newer start of the node's: the Pause was not made under it
    tell({ cmd: 'waits', id: 12 }); await sleep(10); t = now();
    crash(); node.up = true; await sleep(1100);
    out.later = since(t, '/api/player/browser/channel').map(r => r.query);
    // what the page shows is that start, and Play is of it, never of the track before
    t = now();
    push({ ...TRACK, state: 'paused', track_index: 3, song: 'Three', position: 0 }); await sleep(20);
    keys.play(); await sleep(20);
    out.play = [audio.paused, since(t, '/api/player/play').length];
    out.toasts = toasts;
  },
  // The start that waits is of a new queue, under the number the tab knows its own track by
  async same_number() {
    tell({ cmd: 'waits', id: 11 });
    push({ ...TRACK, state: 'loading', song: 'New', position: 0 }); await sleep(20);
    out.shown = shown();
    g.playerSeek(90); await sleep(20);
    out.sought = [audio.currentTime, since(0, '/api/player/seek').length];
  },
  // The stream has landed and sounds; the status that says so is held up behind a slow playlist read: the page
  // still says "loading" (its button spins and takes no tap), or "stopped"
  async first_pause() {
    for (const [i, state] of ['loading', 'stopped'].entries()) {
      push({ ...TRACK, state, position: 0 }); await sleep(20);
      audio.pause(); await sleep(10);
      tell({ cmd: 'load', url: '/m/2', play: true, position: 0, queue_index: 2, media: 'f2', epoch: 9 + i,
             meta: {}, queue: [entry(2), entry(3)] });
      await sleep(20);
      const t = now();
      out[state] = [audio.paused, shown()[0]];
      g.togglePlayPause(); await sleep(20);
      out[state].push(audio.paused, since(t, '/api/player/play').length, words(t));
    }
    out.toasts = toasts;
  },
  // No answer and no error (a phone out of its Wi-Fi): the stream looks alive for 45 s, the tab plays on by its list
  async silence() {
    node.hangs = true;
    audio.finish(); await sleep(1050);
    audio.runTo(1); await sleep(10);
    out.next = shown();
    g.togglePlayPause(); await sleep(20);
    out.paused = [audio.paused, shown()];
    g.togglePlayPause(); await sleep(20);
    out.again = [audio.paused, shown()[0]];
    out.toasts = toasts; out.asked = log.filter(r => /\/(pause|play)$/.test(r.path)).length;
  },
  // The next slot's stream is still to come: the tab goes on to its address, the page says so, and the music begins
  // as the request is answered, with no word on the channel
  async comes() {
    tell({ cmd: 'queue', queue: [entry(2), toCome(3), entry(4)] }); await sleep(20);
    out.ahead = since(0, '/m/queued/t3').length + since(0, '/m/4').length * 10;
    node.event = b => b.event === 'advanced' ? { queue: [toCome(3), entry(4)], waits: 0 } : null;
    const t = now();
    audio.finish(); push(LOADING); await sleep(1100);
    audio.dispatchEvent(new Event('timeupdate')); await sleep(10);
    out.waits = [audio.src, audio.paused, shown()]; out.posted = posted(t);
    const claim = g.browserRenderer._claim();
    out.claim = [claim.get('event'), claim.get('media'), claim.get('queue_index')];
    arrives('/m/queued/t3'); await sleep(20);
    out.plays = [shown(), posted(t).slice(-1)[0], asked.filter(u => u === '/m/queued/t3').length];
    out.insured = since(0, '/m/queued/t3').length;
  },
  // What came of the wait is nothing: said once, with no pause beside it, and the answer starts what follows
  async comes_not() {
    node.event = b => b.event === 'ended' ? { directive: { cmd: 'load', ...toCome(3), play: true, position: 30, epoch: 8,
                                                           queue: [toCome(3), entry(4)] } }
      : b.event === 'failed' ? { directive: { cmd: 'load', ...entry(4), play: true, position: 0, epoch: 9, queue: [entry(4)] } } : null;
    tell({ cmd: 'queue', queue: [entry(2)] }); await sleep(10);
    const t = now();
    audio.finish(); await sleep(20);
    push({ ...LOADING, position: 30 }); await sleep(20);
    const p = painted.length;
    fails('/m/queued/t3'); await sleep(30);
    push({ ...TRACK, track_index: 4, song: 'Four', position: 0 }); await sleep(20);
    out.posted = posted(t); out.shown = painted.slice(p).map(x => x[0]); out.src = audio.src;
    // the same load told on the channel too, late, and one before it: the tab knows them by their epochs
    audio.runTo(9);
    for (const epoch of [8, 9]) tell({ cmd: 'load', ...entry(4), play: true, position: 0, epoch, queue: [entry(4)] });
    await sleep(20);
    out.twice = [audio.currentTime, asked.filter(u => u === '/m/4').length];
  },
  // The lock screen's Pause under the wait, a Seek, then Play: the wait goes on, from the second sought
  async comes_paused() {
    tell({ cmd: 'queue', queue: [entry(2), toCome(3)] }); await sleep(10);
    audio.finish(); push(LOADING); await sleep(20);
    let t = now();
    keys.pause(); await sleep(20);
    out.paused = [audio.paused, shown()[0], words(t), since(t, '/api/player/pause').length];
    push({ ...LOADING, state: 'paused' }); await sleep(10);
    g.playerSeek(90); await sleep(10);
    t = now();
    g.togglePlayPause(); await sleep(20);
    out.again = [audio.paused, shown()[0], words(t), since(t, '/api/player/play').length];
    arrives('/m/queued/t3'); await sleep(20);
    out.from = [audio.currentTime, posted(t).slice(-1)[0]];
  },
  // A freeze takes the element's request away with no word: the page's return asks again. One that had failed with
  // the network away is said again
  async comes_frozen() {
    tell({ cmd: 'queue', queue: [entry(2), toCome(3)] }); await sleep(10);
    audio.finish(); push(LOADING); await sleep(20);
    held.clear();
    winEvents.dispatchEvent(new CustomEvent('sautium:wake')); await sleep(10);
    out.asked = asked.filter(u => u === '/m/queued/t3').length;
    crash(); fails('/m/queued/t3'); await sleep(20);
    out.stands = [shown()[0], g.browserRenderer._claim().get('event')];
    node.up = true;
    const t = now();
    docEvents.dispatchEvent(new Event('resume')); await sleep(20);
    out.said = posted(t);
    push({ ...LOADING, state: 'loading', ui_build: 2 }); await sleep(20);
    out.reloads = reloads;                      // a new frontend waits for the music to begin
  },
  // Its stream has broken off and the element errors: Pause holds it, Play is the node's
  async broken() {
    g.browserRenderer._clearBlobs();
    audio.error = { code: 2 }; audio.dispatchEvent(new Event('error')); await sleep(10);
    let t = now();
    keys.pause(); await sleep(20);
    out.held = audio.paused; out.words = words(t); out.asked = since(t, '/api/player/pause').length;
    push({ ...TRACK, state: 'stopped' }); await sleep(20);
    t = now(); g.togglePlayPause(); await sleep(20);
    out.play = since(t, '/api/player/play').length;
  },
  // The node's answer to an advance the tab made by itself says a start waits
  async answered() {
    node.event = b => b.event === 'advanced' ? { queue: [entry(3), entry(4)], waits: 21 } : null;
    const t = now();
    audio.finish(); await sleep(30);
    out.first = audio.src;
    audio.finish(); await sleep(30);
    out.posted = posted(t).map(p => p[0]); out.src = audio.src;
    g.browserRenderer.detach();
    out.let_go = [g.browserRenderer.waits, g.browserRenderer.left];
  },
  // The track that plays out under it: its end goes to the node, nothing of the tab's list follows
  async plays_out() {
    tell({ cmd: 'waits', id: 11 }); tell({ cmd: 'queue', queue: [entry(2), entry(3)] }); await sleep(10);
    const t = now();
    audio.finish(); await sleep(20);
    out.posted = posted(t).map(p => p[0]); out.src = audio.src;
    tell({ cmd: 'load', url: '/m/9', play: true, position: 0, queue_index: 3, media: 'f3', epoch: 8,
           meta: {}, queue: [entry(3), entry(4)] });
    await sleep(20);
    out.next = [audio.src, audio.paused];
    audio.finish(); await sleep(20);
    out.after = audio.src;                   // the start came: its list runs as ever
  },
  // A new frontend with the restart: the page reloads once the node holds the tab's second, not before
  async update() {
    crash(); await sleep(20);
    g.togglePlayPause(); await sleep(20);
    node.up = true; node.status = { ...NEWBORN, ui_build: 2 };
    await sleep(1200);
    out.before = reloads;
    push({ ...TRACK, state: 'paused', ui_build: 2 }); await sleep(20);
    out.after = reloads;
  },
  // The node restarted: its list names every stream anew, and some are still to come to it. The track here is
  // where it says, and what this tab holds of the ones ahead plays with no wait; a new queue's stream is another
  async renamed() {
    const s = (n, name, more) => ({ queue_index: n, url: '/m/' + n, media: name + '.t' + n, meta: {}, ...more });
    tell({ cmd: 'load', ...s(2, 'pold'), play: true, position: 0, epoch: 8, queue: [s(2, 'pold'), s(3, 'pold'), s(4, 'pold')] });
    await sleep(60);
    tell({ cmd: 'queue', holds: 'pold.t2', at: 2, queue: [s(2, 'pnew'), toCome(3), s(4, 'pnew')] }); await sleep(20);
    const t = now();
    audio.finish(); await sleep(20);
    out.held = [audio.src.startsWith('blob:'), g.browserRenderer.coming, posted(t).map(p => p[0]), held.size];
    tell({ cmd: 'queue', holds: 'qt3', at: 3, queue: [toCome(3), toCome(4)] }); await sleep(10);
    tell({ cmd: 'load', ...toCome(4), play: true, position: 0, epoch: 9, queue: [toCome(4)] }); await sleep(20);
    out.another = [audio.src, !!g.browserRenderer.coming];
    tell({ cmd: 'queue', holds: 'qt4', at: 1, queue: [{ ...s(1, 'pnew'), media: 'pnew.t4' }] }); await sleep(10);
    out.moved = g.browserRenderer.queueIndex;
  },
  // An answer on its way when a newer word takes hold here: a Stop, then a Pause of the person's in this tab
  async late_answers() {
    let answer;
    node.slow = 20;
    node.event = b => ['ended', 'failed'].includes(b.event) ? answer : null;
    tell({ cmd: 'queue', queue: [entry(2)] }); await sleep(10);
    answer = { directive: { cmd: 'load', ...entry(3), play: true, position: 0, epoch: 8, queue: [entry(3)] } };
    audio.finish(); tell({ cmd: 'stop' }); await sleep(60);
    out.stopped = [audio.src, audio.paused];
    tell({ cmd: 'load', ...toCome(3), play: true, position: 0, epoch: 9, queue: [toCome(3)] }); await sleep(20);
    answer = { directive: { cmd: 'load', ...entry(4), play: true, position: 0, epoch: 10, queue: [entry(4)] } };
    const t = now();
    fails('/m/queued/t3'); await sleep(5);
    out.said = posted(t).map(p => p[0]);
    keys.pause(); await sleep(80);
    out.paused = [audio.src, audio.paused, since(t, '/api/player/browser/event').map(r => [r.body.event, r.body.epoch, r.body.said])];
    push({ ...TRACK, state: 'paused', track_index: 4, song: 'Four' }); await sleep(60);
    g.togglePlayPause(); await sleep(20);
    out.plays = !audio.paused;
    // Another page's Pause, on the channel ahead of the answer that brings the start it was said over; and a Play since
    let n = 20;
    for (const since of ['', 'a Play', 'their own Play']) {
      tell({ cmd: 'load', ...entry(3), play: true, position: 0, epoch: n, n, queue: [entry(3)] }); await sleep(20);
      answer = { directive: { cmd: 'load', ...entry(4), play: true, position: 0, epoch: n + 1, n, queue: [entry(4)] } };
      audio.finish(); await sleep(3);
      tell({ cmd: 'pause', n: n + 1 }); await sleep(3);
      if (since === 'a Play') tell({ cmd: 'play', n: n + 2 });
      if (since === 'their own Play') g.browserRenderer.resumeLocal();
      await sleep(60);
      out['Pause, ' + since] = [audio.src, audio.paused];
      n += 5;
    }
  },
  // Another page's words, told on the channel and in the answers both, whichever comes first
  async told_twice() {
    const plays_on = () => audio.dispatchEvent(new Event('playing'));       // as after every rebuffering
    const last = () => { const b = since(0, '/api/player/browser/event').pop().body; return [b.event, b.said, b.took]; };
    // The node owes a word until an event says the tab has come to it, or brings the person's own, which is newer
    const owes = word => { node.event = b => {
      if (!word || b.took >= word.n) return null;
      if (b.said === 'play' || (b.said === 'pause' && word.cmd !== 'stop')) { const { n } = word; word = null; return { n }; }
      return { directive: word };
    }; };
    const pause = n => ({ cmd: 'pause', n });
    owes(pause(10)); plays_on(); await sleep(40);
    out.answered = [audio.paused, last()];
    tell(pause(11)); await sleep(20);                       // a second, to a tab paused already: no event of it
    owes(pause(11)); g.browserRenderer.resumeLocal(); await sleep(40);
    out.own_play = [audio.paused, last()];
    tell(pause(10)); tell(pause(11)); await sleep(20);      // the first late: its channel was slow, not dead
    out.late = audio.paused;
    owes(pause(12)); plays_on(); await sleep(3); owes({ cmd: 'play', n: 13 }); await sleep(60);     // a Play as the Pause takes hold
    out.play = [audio.paused, last()];
    node.slow = 20;
    owes(pause(14)); plays_on(); g.browserRenderer.pauseLocal(); await sleep(5); g.browserRenderer.resumeLocal(); await sleep(100);
    out.pressed_since = audio.paused;
    tell(pause(14)); await sleep(20);
    out.over = audio.paused;
    owes({ cmd: 'stop', n: 15 }); plays_on(); g.browserRenderer.pauseLocal(); await sleep(120);
    out.stopped = [audio.src, audio.paused];
    tell({ cmd: 'load', ...entry(3), play: true, position: 0, epoch: 8, n: 14, queue: [entry(3)] }); await sleep(20);      // slow too
    out.stays = audio.src;
    const again = { cmd: 'load', ...entry(3), position: 0, queue: [entry(3)] };
    tell({ ...again, play: true, epoch: 9, n: 15 }); await sleep(20); audio.runTo(9);
    tell({ ...again, play: false, epoch: 10, n: 16 }); await sleep(20);     // a Stop, a Play and a Pause, in the one load
    out.held = [audio.src, audio.paused, audio.currentTime];
    crash(); await sleep(20); node.up = true; await sleep(1100);
    out.claim = new URLSearchParams(since(0, '/api/player/browser/channel').pop().query).get('took');
  },
  // One start, by the answer to a tick posted before it and by the channel, in either order, and what the person
  // presses in the tab between the two
  async start_twice() {
    const r = g.browserRenderer, last = () => { const b = since(0, '/api/player/browser/event').pop().body; return [b.event, b.said, b.epoch]; };
    const presses = { nothing: () => {}, pause: () => r.pauseLocal(), seek: () => r.seekLocal(30),
                      next: load => tell({ ...load, ...entry(4), epoch: load.epoch + 1, queue: [entry(4)] }) };
    let epoch = 20;
    const both = async (first, press, slot) => {
      tell({ cmd: 'load', ...entry(2), play: true, position: 40, epoch, n: epoch, queue: [entry(2)] }); await sleep(20);
      audio.runTo(41); await sleep(10);
      const load = { cmd: 'load', ...slot, play: true, position: 0, epoch: epoch + 1, n: epoch, queue: [slot] };
      const older = { ...load, ...entry(5), epoch };
      const from = asked.length;
      node.slow = first === 'answer' ? 2 : 40;
      node.event = b => b.epoch < load.epoch ? { directive: load } : null;
      audio.dispatchEvent(new Event('playing'));
      if (first === 'channel') tell(load);
      await sleep(15);
      if (!slot.coming) audio.runTo(9);
      presses[press](load);
      await sleep(5);
      if (first === 'answer') { tell(load); tell(older); } else { await sleep(60); tell(older); }
      await sleep(20);
      const stood = [audio.src, audio.paused, slot.coming && r.coming ? r.coming.at : audio.currentTime, asked.length - from];
      if (slot.coming && held.has(slot.url)) { arrives(slot.url); await sleep(20); stood.push(audio.paused, audio.currentTime); }
      node.slow = 2; await sleep(50);
      epoch += 5;
      return stood;
    };
    for (const first of ['answer', 'channel']) {
      for (const press of Object.keys(presses)) {
        out[first + ', ' + press] = await both(first, press, entry(3));
        out[first + ', ' + press + ', its stream to come'] = await both(first, press, toCome(3));
      }
    }
    // their Pause as the start is on its way: in the answer to the tick before it, or to that Pause
    for (const ticks of [1, 0]) {
      tell({ cmd: 'load', ...entry(2), play: true, position: 40, epoch, n: epoch, queue: [entry(2)] }); await sleep(20);
      const load = { cmd: 'load', ...entry(3), play: true, position: 0, epoch: epoch + 1, n: epoch, queue: [entry(3)] };
      node.event = b => b.epoch < load.epoch ? { directive: load } : null;
      if (ticks) audio.dispatchEvent(new Event('playing'));
      r.pauseLocal(); await sleep(40); tell(load); await sleep(20);
      out['paused after ' + ticks] = [audio.src, audio.paused, ...last(), epoch];
      epoch += 5;
    }
  },
  // Whose word opens the channel: a person's pick is said with its first try alone, a return is no pick
  async claims() {
    const said = t => since(t, '/api/player/browser/channel').map(r => new URLSearchParams(r.query).get('claims'));
    out.volume = [new URLSearchParams(since(0, '/api/player/browser/channel')[0].query).get('volume')];
    tell({ cmd: 'volume', level: 30 }); await sleep(10);
    out.reload = said(0);                       // attached at a status, by the claim the session keeps
    let t = now();
    crash(); await sleep(20); node.up = true; await sleep(1100);
    out.back = said(t);
    out.volume.push(new URLSearchParams(since(t, '/api/player/browser/channel').pop().query).get('volume'));
    t = now();
    g.browserRenderer.attach({ claims: true }); await sleep(20);
    out.picked = [...said(t), audio.paused]; out.channels = [...live].filter(c => c.kind === 'channel').length;
    tell({ cmd: 'released' }); await sleep(20);
    out.released = [g.browserRenderer.active, session.get('sautiumBrowserRenderer') || null, audio.src];
    // the orphaned output, taken by a Play; its first try does not get through
    push({ ...TRACK, state: 'stopped', output: { ...TRACK.output, renderer_attached: false } }); await sleep(20);
    t = now(); node.up = false;
    g.playerCmd('play'); await sleep(20); node.up = true; await sleep(1100);
    out.play = said(t);
    // a Play in a tab whose channel is away is that tab's pick; one with its channel there needs none
    tell({ cmd: 'load', url: '/m/2', play: false, position: 0, queue_index: 2, media: 'f2', epoch: 8, meta: {},
           queue: [entry(2)] });
    push({ ...TRACK, state: 'paused' }); await sleep(20);
    crash(); await sleep(20);
    t = now();
    g.togglePlayPause(); await sleep(20); node.up = true; await sleep(1100);
    crash(); await sleep(20); node.up = true; await sleep(1100);
    out.played = said(t);
    push({ ...TRACK, state: 'paused' }); tell({ cmd: 'pause' }); await sleep(20);
    t = now();
    g.togglePlayPause(); await sleep(20);
    crash(); await sleep(20); node.up = true; await sleep(1100);
    out.there = said(t);
  },
  // A page that renders nothing: its Pause needs the node, and is said when the node is away
  async another_page() {
    push({ ...TRACK, state: 'playing' }); await sleep(20);
    crash(); await sleep(400);
    out.disconnected = shown()[0];
    let t = now();
    g.togglePlayPause(); await sleep(20);
    out.button = ['play', 'pause'].filter(word => since(t, '/api/player/' + word).length);
    toasts.splice(0);
    t = now();
    g.playerCmd('pause'); g.playerSeek(5); await sleep(20);
    out.asked = since(t, '/api/player/pause').length;
    out.toasts = toasts.map(x => x[0]).sort();
  },
};
(async () => {
  await sleep(40);
  if (scenario !== 'another_page') {
    session.set('sautiumBrowserRenderer', '1');
    push({ ...TRACK, position: 39 });        // the page attaches at a status that names its output
    await sleep(20);
    tell({ cmd: 'load', url: '/m/2', play: true, position: 40, queue_index: 2, media: 'f2', epoch: 7,
           meta: { title: 'Two' }, queue: [entry(2), entry(3)] });
    await sleep(40);
    audio.runTo(40);
    await sleep(20);
  }
  painted.length = 0;
  await scenarios[scenario]();
  process.stdout.write(JSON.stringify(out), () => process.exit(0));
})().catch(e => { process.stderr.write(String(e && e.stack)); process.exit(1); });
"""


def _run(scenario: str) -> dict:
    proc = subprocess.run([NODE, "-e", _PAGE, "--", str(STATIC / "app-shell.js"), str(STATIC / "sha256.js"),
                           str(STATIC / "auth.js"), str(STATIC / "player.js"), scenario],
                          capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    return json.loads(proc.stdout)


def _says(query: str) -> dict:
    said = {k: v[0] for k, v in parse_qs(urlparse(query).query).items()}
    assert int(said.pop("seq")) > 10 ** 12         # from the clock: a page loaded again counts on
    said.pop("tab"), said.pop("volume")
    return said


def test_a_pause_in_the_tab_that_plays_needs_no_node():
    """The owner's smoke of 0.3.17: the node had crashed, the tab played on
    from what it had, and Pause answered "Playback unavailable" twice while the
    music went on. The element stops at the tap, the page shows it, nothing is
    asked of the node and nothing is said; Play goes on from the same second;
    the lock screen's Pause and a Seek likewise."""
    out = _run("outage")
    assert out["at_the_tap"] is True
    assert out["shown"] == ["paused", 2, "Two", 40] and out["asked"] == 0
    assert out["again"] == [False, 40, "playing", 0]
    assert out["key"] == [True, "paused"]
    assert out["sought"] == [90, 90, 0]
    assert out["toasts"] == []


def test_a_tab_that_plays_through_a_long_outage_keeps_its_player():
    """Ten seconds into an outage the page took its player away — and the
    Pause with it — over music that went on. The tab that renders keeps it, on
    the track its own list has reached; the strip says the link is down."""
    out = _run("long_outage")
    assert out["links"] == [False] and out["disconnected"] == 0
    assert out["shown"] == ["playing", 2, "Two", 40]
    assert out["next"][:3] == ["playing", 3, "Three"]
    assert out["paused"][0] is True and out["paused"][1][:3] == ["paused", 3, "Three"]
    assert (out["on"], out["broken"]) == ("playing", "paused")
    assert out["toasts"] == []


def test_a_node_back_with_its_clock_not_set_is_no_lost_link():
    """PRECHECK-1 B3: the node answers and refuses all a page sends while the
    two clocks are more than a minute apart. The shell hears that the link is
    not lost (the strip has the clocks' own words), the tab that plays keeps
    its player and its Pause, and the first request the node takes brings the
    stream back at once, with no word of a lost link between the two."""
    out = _run("clocks")
    assert out["away"] == [False]
    assert out["refused"] == [[False, True], [True]]
    assert out["paused"] == [True, "paused"]
    assert out["later"] == [False, True]
    assert out["taken"] == [[False, True], [True, False], 1, "playing"]
    assert out["stays"] == [False, True]
    assert out["toasts"] == []


def test_the_clocks_word_leaves_an_idle_page_as_its_window_comes_back():
    """The stream opened before the clocks parted proves nothing of them, and
    an idle page asks for nothing: a window back in focus asks once, a page
    shown again re-opens its stream. No timer asks."""
    out = _run("clocks_idle")
    assert out["clocksRight"] == 0 and out["begins"] is True
    assert out["stillOff"] == [True, 2]
    assert out["idle"] is True
    assert out["focus"] == [False, 1, 0]
    assert out["shown"] == [False, 0, 1]
    assert out["links"] == []


def test_the_node_back_from_a_restart_hears_the_tab_at_once():
    """The channel sat out its backoff (1, 2, 4, 8 s) with the node back: 8 s
    in which it knew no tab, said "stopped", and answered a Pause nobody
    heard. The first event it answers ends the wait; the channel opens saying
    what the tab holds. Meanwhile the page shows what sounds, not the queue's
    first track, and a tap pauses it — read as a Play, it started the queue
    from the top."""
    out = _run("back")
    (after, query), = out["channel"]
    assert after < 50 and out["events"] == 1, out
    assert _says(query) == {"event": "timeupdate", "position": "47", "duration": "200", "queue_index": "2",
                            "epoch": "7", "media": "f2", "took": "0"}
    assert out["shown"][:3] == ["playing", 2, "Two"] and out["flicker"] == 0
    assert out["floor"], "what the new connection calls old news"
    assert out["paused"] == [True, "paused"] and out["sent"] == [0, 0]
    assert out["posted"] == [["paused", 2, 47]]


def test_a_node_that_answers_and_turns_the_streams_away_is_not_hammered():
    """The end of an outage is said once: each stream tries again at it, and
    sits out its schedule after that."""
    out = _run("turned_away")
    assert out["tries"] <= 4 and out["reached"] == 1 and out["after_abort"] == 1, out


def test_a_pause_made_while_the_node_was_away_reaches_it_as_the_channel_opens():
    out = _run("paused_then_back")
    said = _says(out["channel"][0])
    assert (said["event"], said["queue_index"], said["position"], said["said"]) == ("paused", "2", "40", "pause"), out
    assert out["sounds"] is False and out["shown"] == ["paused", 2, "Two", 40]


def test_a_pause_with_the_node_there_is_the_elements_too():
    """One path for a Pause, the node up or not: its element's event tells the
    node. A status said a moment before the tap does not flip the button."""
    out = _run("ordinary")
    assert out["at_the_tap"] is True and out["shown"] == "paused" and out["late"] == "paused"
    assert out["posted"] == [["paused", 2, 40]] and out["asked"] == 0
    assert out["seq"] == sorted(set(out["seq"])) and len(out["seq"]) >= 3
    assert out["resumed"] == [False, 0]
    assert out["toasts"] == []


def test_what_other_pages_ask_still_comes_by_the_node():
    out = _run("told")
    assert out["paused"] == [True, "paused"]
    assert out["next"] == ["playing", 3, "Three", 0]


def test_a_pause_under_a_start_that_waits_is_one_word_and_names_the_start():
    """The page shows the slot that will start; what sounds is the track
    before it. The Pause stops the element, its event tells the node to drop
    the start, and the claim says it again of that very start alone. Nothing
    is sent beside it that could fail and be said as a failure."""
    out = _run("waiting")
    assert out["shown"] == ["loading", 3, "Three", 0]
    assert out["paused"] is True and out["words"] == [["paused", "pause"]] and out["asked"] == 0
    assert [(c["said"], c["waits"]) for c in map(_says, out["claim"])] == [("pause", "11")]
    assert [(c.get("said"), c["waits"]) for c in map(_says, out["later"])] == [(None, "12")]
    assert out["play"] == [True, 1] and out["toasts"] == []


def test_a_start_that_waits_under_the_tabs_own_number_is_the_nodes():
    out = _run("same_number")
    assert out["shown"] == ["loading", 2, "New", 0]
    assert out["sought"] == [40, 1]


def test_the_first_pause_after_a_stream_begins_is_a_pause():
    """The owner, on a fresh node with no crash: the first press of Pause over
    a stream "as if there was no click". The page said "loading" over sound
    that had begun, its button spinning and taking no tap; said "stopped", the
    press became a Play. The element says it: it sounds."""
    out = _run("first_pause")
    assert out["loading"] == [False, "playing", True, 0, [["paused", "pause"]]]
    assert out["stopped"][0] is False and out["stopped"][2:] == [True, 0, [["paused", "pause"]]]
    assert out["toasts"] == []


def test_a_tab_whose_node_falls_silent_shows_and_pauses_what_it_plays():
    out = _run("silence")
    assert out["next"][:3] == ["playing", 3, "Three"]
    assert out["paused"][0] is True and out["paused"][1][:3] == ["paused", 3, "Three"]
    assert out["again"] == [False, "playing"] and out["toasts"] == [] and out["asked"] == 0


def test_a_broken_stream_is_held_by_pause_and_played_by_the_node():
    """Left unpaused, the element went on by itself when its bytes came."""
    out = _run("broken")
    assert out["held"] is True and out["words"] == [["error", "pause"]] and out["asked"] == 0
    assert out["play"] == 1


def test_the_answer_to_the_tabs_own_advance_holds_its_list_back():
    out = _run("answered")
    assert out["first"] == "/m/3" and out["src"] == "/m/3"
    assert out["posted"] == ["advanced", "playing", "ended"]
    assert out["let_go"] == [0, None]


def test_nothing_of_the_tabs_list_follows_while_a_start_waits():
    """The tab went on to its own next track at the old one's end: a wait
    whose stream came a moment later cut it, one that came late lost to it."""
    out = _run("plays_out")
    assert out["posted"] == ["ended"] and out["src"] == "/m/2"
    assert out["next"] == ["/m/9", False] and out["after"] == "/m/4"


def test_a_stream_still_to_come_is_waited_for_by_the_element():
    """The next slot's stream had not landed: the tab was given no address, the
    element errored and the album ended there (B-557). It waits at the address
    in its list, asked for by the element alone — nothing is fetched ahead of a
    stream that is not there — and says it plays only when it does."""
    out = _run("comes")
    assert out["ahead"] == 10
    assert out["waits"] == ["/m/queued/t3", False, ["loading", 3, "Three", 0]]
    assert out["posted"] == [["advanced", 3, 0]]
    assert out["claim"] == ["loading", "qt3", "3"]
    assert out["plays"] == [["playing", 3, "Three", 0], ["playing", 3, 0], 1] and out["insured"] == 1


def test_a_wait_that_comes_to_nothing_says_so_once_and_what_follows_starts():
    out = _run("comes_not")
    assert out["posted"] == [["ended", 2, 200], ["failed", 3, 30], ["playing", 4, 0]]
    assert "paused" not in out["shown"] and out["src"] == "/m/4"
    assert out["twice"] == [9, 1]


def test_a_pause_under_a_wait_for_the_stream_is_the_elements_and_play_waits_on():
    out = _run("comes_paused")
    assert out["paused"] == [True, "paused", [["paused", "pause"]], 0]
    assert out["again"] == [False, "loading", [["loading", "play"]], 0]
    assert out["from"] == [90, ["playing", 3, 90]]


def test_a_wait_outlives_a_freeze_of_the_page_and_an_outage():
    out = _run("comes_frozen")
    assert out["asked"] == 2
    assert out["stands"] == ["loading", "failed"] and out["said"] == [["failed", 3, 0]]
    assert out["reloads"] == 0


def test_a_new_frontend_waits_for_the_node_to_hold_the_tabs_second():
    """A restart that brings a new page: reloaded before the channel was open,
    the page lost the slot and the second with its element, and Play began the
    queue from its first track."""
    assert _run("update") == {"before": 0, "after": 1}


def test_what_the_tab_holds_ahead_outlives_a_restart_of_the_node():
    """Its list names each stream anew: the tracks fetched ahead, the one
    insurance of a phone whose network is parked, were waited for again."""
    out = _run("renamed")
    assert out["moved"] == 1
    assert out["held"] == [True, None, ["advanced", "playing"], 0]
    assert out["another"] == ["/m/queued/t4", True]


def test_an_answer_starts_nothing_over_a_newer_stop_or_pause():
    out = _run("late_answers")
    assert out["stopped"] == ["", True]
    assert out["said"] == ["failed"]
    src, paused, events = out["paused"]
    assert (src, paused) == ("/m/4", True)
    assert events[-1] == ["paused", 10, "pause"]            # the node hears of it, in the load's own epoch
    assert out["plays"] is True
    assert out["Pause, "] == ["/m/4", True]
    assert out["Pause, a Play"] == ["/m/4", False] == out["Pause, their own Play"]


def test_a_word_of_another_page_takes_hold_once_and_never_over_a_newer_one():
    """A Pause told on a dead channel came in no answer; then it came in one, and
    once more as a slow channel caught up, over the Play since; and a Play said
    as it took hold was lost (OUTPUT-LOWS-1). Each has a number, which the tab
    passes over once it has come to it, and says with its every event."""
    out = _run("told_twice")
    assert out["answered"] == [True, ["paused", None, 10]]
    assert out["own_play"] == [False, ["playing", "play", 11]]
    assert out["late"] is False
    assert out["play"] == [False, ["playing", None, 13]]
    assert out["pressed_since"] is False and out["over"] is False
    assert out["stopped"] == ["", True] == [out["stays"], True]
    assert out["held"] == ["/m/3", True, 0] and out["claim"] == "16"


def test_a_start_told_twice_is_made_once():
    """A tick of the track before, posted just before a tap on another page, is
    answered with the start (it may have been told on a dead channel), and a
    live channel brings it as well: whichever comes second is passed over, and
    so is an older one."""
    out = _run("start_twice")
    for first in ("answer", "channel"):
        assert out[f"{first}, nothing"] == ["/m/3", False, 9, 1]
        assert out[f"{first}, pause"] == ["/m/3", True, 9, 1]
        assert out[f"{first}, seek"] == ["/m/3", False, 30, 1]
        assert out[f"{first}, next"] == ["/m/4", False, 0, 2]           # the start of that Next, once
        coming = {press: out[f"{first}, {press}, its stream to come"] for press in ("nothing", "pause", "seek", "next")}
        assert coming == {"nothing": ["/m/queued/t3", False, 0, 1, False, 0], "pause": ["/m/queued/t3", True, 0, 1, True, 0],
                          "seek": ["/m/queued/t3", False, 30, 1, False, 30], "next": ["/m/4", False, 0, 2, False, 0]}
    # pressed as the start was on its way: held by it, and the node is told so, in the start's own epoch
    for ticks in (0, 1):
        *stands, before = out[f"paused after {ticks}"]
        assert stands == ["/m/3", True, "paused", "pause", before + 1]


def test_only_a_persons_pick_claims_the_output():
    out = _run("claims")
    assert out["reload"] == [None] and out["back"] == [None]
    assert out["picked"] == ["1", False] and out["channels"] == 1
    assert out["released"] == [False, None, ""]
    assert out["play"] == ["1", None]
    assert out["played"] == ["1", None] and out["there"] == [None]
    assert out["volume"] == ["100", "30"]           # what its element plays at, at each opening


def test_the_lock_screen_shows_what_the_track_s_file_wears():
    """By the file's own address, as Now Playing's rows ask: the cover the
    list named may have gone since, and the browser asks for one picture."""
    webp = "image/webp"
    assert _run("lock_screen") == {"file": [["/api/covers/by-media/7?v=2", webp]], "held": [["/api/covers/album", webp]],
                                   "streamed": [["/api/covers/art?url=https%3A%2F%2Fimg.test%2Fa.jpg", None]], "none": []}


def test_a_pause_from_a_page_that_plays_nothing_is_said_when_the_node_is_away():
    out = _run("another_page")
    assert out["disconnected"] == "disconnected"
    assert out["button"] == ["pause"]               # what the button of an open Now Playing still shows
    assert out["asked"] == 1 and out["toasts"] == ["pause", "seek"]
