#!/usr/bin/env node
/* scripts/ui-shots.mjs — Sautium UI screenshots at several viewport widths.
 *
 * Drives a headless Chrome over CDP with nothing but Node 22 (built-in
 * WebSocket) and writes one PNG per route × viewport plus a contact sheet.
 * Written for the WSL setup: Chrome comes from puppeteer's download cache,
 * its runtime libraries from a `dpkg -x` directory (no sudo), the device
 * token from the running backend container.
 *
 *   node scripts/ui-shots.mjs --out tmp/ui-shots/baseline --widths 360x800
 *   node scripts/ui-shots.mjs --ids artist=<uuid>,album=<uuid>,genre=<uuid>,session=<uuid>
 *   node scripts/ui-shots.mjs --compare tmp/ui-shots/baseline tmp/ui-shots/after
 *   node scripts/ui-shots.mjs --out tmp/ui-shots/readme --widths 360x800 --viewport \
 *     --routes home,home+np,more/hqplayer,discovery --inject <a file typing the query>
 *
 * Options (defaults in DEFAULTS):
 *   --url       backend origin
 *   --out       output directory (tmp/ is git-ignored)
 *   --widths    comma list of WxH viewports
 *   --routes    comma list of hash routes; a `+np`, `+queue`, `+ai`,
 *               `+more`, `+confirm` or `+toast` suffix opens that overlay
 *               on top of the route; on an album, `+addalbum` and
 *               `+addtrack` open its Queue bar and its first track's
 *   --ids       entity ids, rendered as home/<kind>/<id>
 *   --artboards directory of reference PNGs named <slug>@<width>.png,
 *               shown beside the shots in the contact sheet when present
 *   --chrome    Chrome binary (default: newest under ~/.cache/puppeteer/chrome)
 *   --libs      directory holding usr/lib/x86_64-linux-gnu (LD_LIBRARY_PATH)
 *   --token     device token (else $SAUTIUM_TOKEN, else `docker exec`)
 *   --quiet     ms of DOM silence that counts as settled (default 500;
 *               raise it for a build that does not publish
 *               window.sautiumRendered)
 *   --inject    a JS file evaluated in the page after every route (and
 *               overlay) has settled, before the shot — for public
 *               screenshots: type a query, blur an e-mail or a price. May
 *               return a promise; the page settles again afterwards
 *   --viewport  (a flag) capture every screen at the viewport alone, as a
 *               phone shows it with its fixed bars in place, instead of
 *               full-page — the README's frames
 *   --boxes     (a flag) beside every shot, <shot>.boxes.json: the box of
 *               every element drawn, read at the frame's own size — what
 *               --proportion compares
 *   --overflow  (a flag) overflow.log: on every screen, what reaches past
 *               the viewport's edge, what text a box cuts (an ellipsis, a
 *               clamp, a hard cut) and what text spills out of its box —
 *               run it at 360
 *   --static    a directory that answers the page's /static/ requests in
 *               the node's place (another tree's backend/static): a before
 *               and an after from one running node, its state unchanged. The
 *               page's own HTML (/) is still the node's
 *   --page-zoom a factor (1.25): the browser's page zoom on the frame — the
 *               page --widths ÷ the factor CSS px wide, each CSS px the
 *               factor's screen pixels. --proportion against a run without
 *               it: the text on the screen must grow (zoom works) — never
 *               the same picture (ZOOM UNDONE)
 *   --text-zoom a factor (1.5): Chrome for iOS's Zoom Text, written as
 *               Chrome writes it (-webkit-text-size-adjust inline on the
 *               body). The page's lock (style.css) outranks it: the frame
 *               must not change. Phone widths only (Blink honours it under
 *               the mobile emulation set below 768)
 *
 *   node scripts/ui-shots.mjs --proportion <dir at 360> <dir at 430> [--tolerance 2]
 *               the phone design is one picture: in the wider frame the root,
 *               every element's size and font and its place in the box
 *               around it are the 360 frame's times the widths' ratio, within
 *               the tolerance (CSS px). Shoot both with --boxes at the same
 *               design height (430 × 768 beside 360 × 643), one width a folder.
 *               Two folders of one width, one shot with --text-zoom: the
 *               text-size lock holds when the zoomed frame is the same picture
 *
 * Never waits for network idle: the SSE stream keeps a connection open
 * forever. A route counts as rendered when fonts are ready and the DOM has
 * been quiet for 500 ms (mini-player progress ticks excluded), capped at
 * 8 s. Screens are captured full-page (at the viewport under --viewport),
 * overlays at viewport size.
 *
 * Every Content-Security-Policy violation a screen meets — refused, or only
 * reported under a report-only policy — goes to csp.log beside errors.log,
 * the first load's (the sign-in gate, then the app) included.
 */

import { execFileSync, spawn } from 'node:child_process';
import { inflateSync } from 'node:zlib';
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const DEFAULTS = {
  url: 'http://localhost:8800',
  out: 'tmp/ui-shots',
  widths: '360x800,834x1194,1194x834,1280x800,1440x900',
  routes: [
    'home', 'home+np', 'home+queue', 'home+ai', 'home+more',
    'discovery', 'friends',
    'more/library', 'more/output', 'more/profile', 'more/hqplayer', 'more/ai',
    'more/sync', 'more/phantoms', 'more/databases',
    'more/gear-system', 'more/gear-advisor',
  ].join(','),
  ids: '',
  artboards: '',
  chrome: '',
  libs: '',
  token: process.env.SAUTIUM_TOKEN || '',
  quiet: '500',
  inject: '',
  'text-zoom': '',
  'page-zoom': '',
  tolerance: '2',
  static: '',
};

const OVERLAYS = {
  np: {
    needs: `!document.getElementById('miniPlayer').hidden`,
    open: `document.getElementById('miniPlayer').click()`,
    close: `document.getElementById('npClose').click()`,
  },
  queue: {
    needs: `!document.getElementById('miniPlayer').hidden`,
    open: `document.getElementById('miniPlayer').click(); document.getElementById('npQueueBtn').click()`,
    close: `document.getElementById('queueCloseBtn').click(); document.getElementById('npClose').click()`,
  },
  ai: {
    needs: `!document.getElementById('aiFab').hidden`,
    open: `document.getElementById('aiFab').click()`,
    close: `[...document.querySelectorAll('#aiCloseBtnChat, #aiCloseBtnList')].find(b => b.offsetParent)?.click()`,
  },
  more: {
    needs: 'true',
    open: `document.querySelector('.nav-tab[data-route="more"]').click()`,
    close: `document.querySelector('.more-scrim')?.click()`,
  },
  // The album page's two "Add to: [Next] [End]" bars: the album's (its Queue button) and a track's (its +,
  // with "From here")
  addalbum: {
    needs: `!!document.querySelector('[data-action="queue-album"]')`,
    open: `document.querySelector('[data-action="queue-album"]').click()`,
    close: `document.querySelector('.album-actions.is-confirming [data-action="queue-album"]')?.click()`,
  },
  addtrack: {
    needs: `!!document.querySelector('.track-row .track-add')`,
    open: `document.querySelector('.track-row .track-add').click()`,
    close: `document.querySelector('.track-row.is-confirming .track-add')?.click()`,
  },
  // A question (confirmDestructive's sheet) and a toast, as any screen raises them
  confirm: {
    needs: 'typeof window.confirmDestructive === "function"',
    open: `window.confirmDestructive({ title: 'Remove this album from the queue?',
      message: 'Its eleven tracks leave the queue; the album stays in your library.' })`,
    close: `document.querySelector('.confirm-overlay [data-cancel]')?.click()`,
  },
  toast: {
    needs: 'typeof window.notices?.toast === "function"',
    open: `window.notices.toast({ kind: 'info', key: 'ui-shots.toast', lasting: true,
      title: 'Added to the queue', text: 'Breadcrumbs — eleven tracks after the one playing' })`,
    close: `document.querySelectorAll('.toast-close').forEach(b => b.click())`,
  },
};

// Every element drawn, keyed by its place in the DOM (the nearest id, then
// each child's index): the same element in two frames has the same key. An
// SVG counts as one box (its parts scale with it); an endless animation's
// box is wherever its clock is, and is left out; a box is read at the
// frame's own size, in document coordinates, with its font size and the key
// of the nearest recorded box around it.
const BOXES = `(() => {
  const keys = new Map(), boxes = {}, keyOfEl = new Map();
  const pathOf = el => {
    const parts = [];
    for (let n = el; n && n !== document.body; n = n.parentElement) {
      if (n.id) { parts.unshift('#' + n.id); break; }
      parts.unshift(n.localName + ':' + [...n.parentElement.children].indexOf(n));
    }
    return parts.join('>');
  };
  const labelOf = el => {
    const cls = typeof el.className === 'string' ? el.className.trim().split(/\\s+/).slice(0, 3).join('.') : '';
    const own = [...el.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent.trim()).filter(Boolean).join(' ').slice(0, 40);
    return el.localName + (el.id ? '#' + el.id : '') + (cls ? '.' + cls : '') + (own ? ' "' + own + '"' : '');
  };
  for (const el of document.body.querySelectorAll('*')) {
    if (['script', 'style', 'template', 'link', 'meta'].includes(el.localName)) continue;
    if (el.parentElement.closest('svg')) continue;
    if (!el.checkVisibility({ checkVisibilityCSS: true })) continue;
    if (el.getAnimations().some(a => a.effect?.getTiming().iterations === Infinity)) continue;
    const r = el.getBoundingClientRect();
    if (!r.width && !r.height) continue;
    const path = pathOf(el), n = keys.get(path) || 0;
    keys.set(path, n + 1);
    const key = n ? path + '~' + n : path;
    keyOfEl.set(el, key);
    let up = el.parentElement;
    while (up && !keyOfEl.has(up)) up = up.parentElement;
    const cs = getComputedStyle(el);
    boxes[key] = [+(r.left + scrollX).toFixed(2), +(r.top + scrollY).toFixed(2), +r.width.toFixed(2),
                  +r.height.toFixed(2), parseFloat(cs.fontSize), labelOf(el), up ? keyOfEl.get(up) : null];
  }
  return { vw: innerWidth, vh: innerHeight, root: parseFloat(getComputedStyle(document.documentElement).fontSize),
           boxes };
})()`;

// What does not fit across: a drawn element past the viewport's edge that no
// box around it clips or scrolls within the screen (a shelf's tiles past the
// edge are the shelf's scroll), a list that scrolls down and across, a box
// that cuts its text — along x by an
// ellipsis or a hard cut, along y by a clamp or a fixed height — and one
// whose text spills out of it over what lies beside (a fixed-height row whose
// label wrapped).
const OVERFLOW = `(() => {
  const vw = innerWidth, past = [], cut = [];
  const labelOf = el => {
    const cls = typeof el.className === 'string' ? el.className.trim().split(/\\s+/).slice(0, 3).join('.') : '';
    return el.localName + (el.id ? '#' + el.id : '') + (cls ? '.' + cls : '');
  };
  const clips = v => v !== 'visible';
  // Text of the box's own drawn outside it, in the frame: not a descendant's
  // that clips, scrolls or is placed on its own (a badge), and by more than
  // the 2 px a glyph's line box may pass a tight button
  const spillOf = (el, r) => {
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    for (let t = walker.nextNode(); t; t = walker.nextNode()) {
      if (!t.textContent.trim()) continue;
      let held = false;
      for (let a = t.parentElement; a && a !== el && !held; a = a.parentElement) {
        const c = getComputedStyle(a);
        held = clips(c.overflowX) || clips(c.overflowY) || ['absolute', 'fixed'].includes(c.position);
      }
      if (held) continue;
      const range = document.createRange();
      range.selectNodeContents(t);
      for (const q of range.getClientRects()) {
        if (q.top >= innerHeight || q.bottom <= 0) continue;        // out of the frame: a scroller's to show
        const how = q.bottom > r.bottom + 2 ? 'spills down' : (q.right > r.right + 2 || q.left < r.left - 2) ? 'spills out' : '';
        if (how) return { how, needs: Math.round(how === 'spills down' ? q.bottom - r.top : q.right - r.left),
                          has: Math.round(how === 'spills down' ? r.height : r.width), text: t.textContent.trim().slice(0, 60) };
      }
    }
    return null;
  };
  for (const el of document.body.querySelectorAll('*')) {
    if (['script', 'style', 'template', 'link', 'meta'].includes(el.localName)) continue;
    if (el.parentElement.closest('svg')) continue;
    if (!el.checkVisibility({ checkVisibilityCSS: true, checkOpacity: true })) continue;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    if (r.right > vw + 0.5 || r.left < -0.5) {
      let held = false;
      for (let a = el.parentElement; a && a !== document.documentElement && !held; a = a.parentElement) {
        if (!clips(getComputedStyle(a).overflowX)) continue;
        const ar = a.getBoundingClientRect();
        held = ar.right <= vw + 0.5 && ar.left >= -0.5;
      }
      if (!held) past.push({ el: labelOf(el), left: Math.round(r.left), right: Math.round(r.right),
                             text: el.innerText?.trim().split('\\n')[0].slice(0, 60) || '' });
    }
    const text = el.innerText?.trim();
    if (!text) continue;
    const cs = getComputedStyle(el);
    const scrolls = v => v === 'auto' || v === 'scroll';
    if (clips(cs.overflowX) && !scrolls(cs.overflowX) && el.scrollWidth > el.clientWidth + 1) {
      cut.push({ el: labelOf(el), how: cs.textOverflow === 'ellipsis' ? 'ellipsis' : 'cut across',
                 needs: el.scrollWidth, has: el.clientWidth, text: text.split('\\n')[0].slice(0, 60) });
    } else if (clips(cs.overflowY) && !scrolls(cs.overflowY) && el.scrollHeight > el.clientHeight + 1) {
      cut.push({ el: labelOf(el), how: cs.webkitLineClamp !== 'none' ? 'clamp' : 'cut down',
                 needs: el.scrollHeight, has: el.clientHeight, text: text.split('\\n')[0].slice(0, 60) });
    } else if (scrolls(cs.overflowX) || scrolls(cs.overflowY)) {
      // A list that scrolls down and also across: content wider than its
      // sheet (a shelf scrolls across alone)
      if (el.scrollHeight > el.clientHeight + 1 && el.scrollWidth > el.clientWidth + 1) {
        past.push({ el: labelOf(el), left: Math.round(r.left), right: Math.round(r.left + el.scrollWidth),
                    text: 'scrolls sideways inside: ' + text.split('\\n')[0].slice(0, 40) });
      }
    } else if (el.clientHeight && (el.scrollHeight > el.clientHeight + 2 || el.scrollWidth > el.clientWidth + 2)) {
      const spill = spillOf(el, r);
      if (spill) cut.push({ el: labelOf(el), ...spill });
    }
  }
  const sideways = document.documentElement.scrollWidth > vw + 0.5 ? document.documentElement.scrollWidth : 0;
  return { vw, sideways, past, cut };
})()`;

// Chrome for iOS's Zoom Text, as Chrome itself does it (its font_size.ts):
// the body's -webkit-text-size-adjust at the percentage, inline. Unlocked it
// scales every text's used size while the root, and so every --px length,
// stays; the page's lock outranks it. Blink honours it under mobile
// emulation, which the harness sets below 768.
const TEXT_ZOOM = factor => `document.body.style.webkitTextSizeAdjust = '${Math.round(factor * 100)}%'`;

const TOKEN_KEY = 'sautium.device_token';

const SETTLE = quiet => `new Promise(resolve => {
  const QUIET = ${quiet}, CAP = 8000, started = performance.now();
  const ignore = '#miniPlayer, #npProgressTrack, #npTimeCurrent, #npTimeTotal';
  let timer = null;
  const finish = () => {
    observer.disconnect(); clearTimeout(timer); clearTimeout(cap);
    resolve(Math.round(performance.now() - started));
  };
  const arm = () => { clearTimeout(timer); timer = setTimeout(finish, QUIET); };
  const observer = new MutationObserver(records => {
    const owner = r => (r.target.nodeType === 1 ? r.target : r.target.parentElement);
    if (records.every(r => owner(r)?.closest(ignore))) return;
    arm();
  });
  observer.observe(document.documentElement,
    { subtree: true, childList: true, attributes: true, characterData: true });
  const cap = setTimeout(finish, CAP);
  document.fonts.ready.then(arm);
})`;

// Cover art arrives without a DOM mutation (<img> decode, CSS background
// fetch), so the quiet DOM says nothing about it. Wait for every <img> and
// every background-image URL in the document before capturing.
const IMAGES_READY = `new Promise(resolve => {
  const urls = new Set();
  for (const el of document.querySelectorAll('*')) {
    const bg = getComputedStyle(el).backgroundImage;
    const m = bg && bg.match(/url\\("?([^")]+)"?\\)/);
    if (m) urls.add(m[1]);
  }
  for (const i of document.images) if (i.loading === 'lazy') i.loading = 'eager';
  const waits = [...document.images].filter(i => !i.complete)
    .map(i => new Promise(r => { i.addEventListener('load', r, { once: true }); i.addEventListener('error', r, { once: true }); }));
  for (const u of urls) waits.push(new Promise(r => { const i = new Image(); i.onload = i.onerror = r; i.src = u; }));
  const cap = setTimeout(resolve, 10000);
  Promise.all(waits).then(() => { clearTimeout(cap); resolve(); });
})`;

// Navigate by hash and wait for the app's own "route painted" promise
// (window.sautiumRendered, set by every render()) when the build publishes
// one; older builds fall back to the quiet-DOM settle alone. The app renders
// on popstate, which a fragment navigation fires before hashchange, so the
// promise read in this hashchange listener is the new route's. (Headless
// Chrome only: the app itself never navigates by fragment — see navigate().)
const GO_TO = hash => `new Promise(resolve => {
  const target = ${JSON.stringify('#' + hash)};
  // A renderer whose promise never settles must not hang the run: after
  // 15 s the quiet-DOM settle that follows is the only signal left.
  const capped = p => Promise.race([p.then(() => 'rendered'), new Promise(r => setTimeout(() => r('timeout'), 15000))]);
  const done = () => resolve(window.sautiumRendered ? capped(window.sautiumRendered) : 'quiet');
  if (location.hash === target) return done();
  addEventListener('hashchange', done, { once: true });
  location.hash = target;
})`;

const TWO_FRAMES = 'new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))';

// Evaluated by DevTools in every new document before the page's own scripts
// (and outside the page's policy): the violations it meets, kept until read.
const CSP_WATCH = `addEventListener('securitypolicyviolation', e => {
  (window.__cspViolations = window.__cspViolations || []).push([e.disposition, e.effectiveDirective,
    e.blockedURI || '-', (e.sourceFile || '?') + ':' + e.lineNumber].join(' '));
});`;

function parseArgs(argv) {
  const opts = { ...DEFAULTS, compare: null, proportion: null, viewport: false, boxes: false, overflow: false };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === '--compare') { opts.compare = [argv[++i], argv[++i]]; continue; }
    if (arg === '--proportion') { opts.proportion = [argv[++i], argv[++i]]; continue; }
    if (['--viewport', '--boxes', '--overflow'].includes(arg)) { opts[arg.slice(2)] = true; continue; }
    const key = arg.startsWith('--') ? arg.slice(2) : null;
    if (!key || !(key in DEFAULTS)) throw new Error(`unknown option ${arg}`);
    opts[key] = argv[++i];
  }
  return opts;
}

function findChrome() {
  const root = join(homedir(), '.cache', 'puppeteer', 'chrome');
  const version = name => name.split('-')[1].split('.').map(Number);
  const builds = existsSync(root)
    ? readdirSync(root).filter(d => d.startsWith('linux-'))
        .sort((a, b) => version(a).reduce((acc, n, i) => acc || n - version(b)[i], 0))
    : [];
  if (!builds.length) throw new Error(`no Chrome under ${root}; pass --chrome`);
  return join(root, builds.at(-1), 'chrome-linux64', 'chrome');
}

function deriveToken() {
  const py = 'from auth_hmac import secret_path; from device_auth import current_token; '
    + 'print(current_token(secret_path().read_bytes().strip()))';
  return execFileSync('docker', ['exec', 'sautium-backend', 'python3', '-c', py], { encoding: 'utf8' }).trim();
}

function launchChrome(chromePath, libs) {
  const userData = mkdtempSync(join(tmpdir(), 'sautium-ui-shots-'));
  const env = { ...process.env };
  if (libs) {
    env.LD_LIBRARY_PATH = [join(resolve(libs), 'usr/lib/x86_64-linux-gnu'), env.LD_LIBRARY_PATH]
      .filter(Boolean).join(':');
  }
  const proc = spawn(chromePath, [
    '--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
    '--hide-scrollbars', '--no-first-run',
    '--no-default-browser-check', `--user-data-dir=${userData}`,
    '--remote-debugging-port=0', '--window-size=1440,900', 'about:blank',
  ], { env, stdio: ['ignore', 'ignore', 'pipe'] });
  return new Promise((resolvePromise, reject) => {
    let stderr = '';
    proc.stderr.on('data', chunk => {
      stderr += chunk;
      const match = stderr.match(/DevTools listening on (ws:\/\/\S+)/);
      if (match) resolvePromise({ proc, wsUrl: match[1], userData });
    });
    proc.on('exit', code => reject(new Error(`Chrome exited with ${code}:\n${stderr}`)));
  });
}

class Cdp {
  constructor(ws) {
    this.ws = ws;
    this.seq = 0;
    this.pending = new Map();
    this.listeners = new Map();
    ws.addEventListener('message', ev => this._onMessage(JSON.parse(ev.data)));
  }

  static async connect(url) {
    const ws = new WebSocket(url);
    await new Promise((resolvePromise, reject) => {
      ws.addEventListener('open', resolvePromise, { once: true });
      ws.addEventListener('error', reject, { once: true });
    });
    return new Cdp(ws);
  }

  _onMessage(msg) {
    if (msg.id !== undefined) {
      const call = this.pending.get(msg.id);
      this.pending.delete(msg.id);
      if (msg.error) call.reject(new Error(`${call.method}: ${msg.error.message}`));
      else call.resolve(msg.result);
      return;
    }
    const key = `${msg.sessionId || ''}:${msg.method}`;
    for (const fn of this.listeners.get(key) || []) fn(msg.params);
  }

  send(method, params = {}, sessionId) {
    const id = ++this.seq;
    const msg = { id, method, params };
    if (sessionId) msg.sessionId = sessionId;
    return new Promise((resolvePromise, reject) => {
      this.pending.set(id, { method, resolve: resolvePromise, reject });
      this.ws.send(JSON.stringify(msg));
    });
  }

  on(method, sessionId, fn) {
    const key = `${sessionId || ''}:${method}`;
    if (!this.listeners.has(key)) this.listeners.set(key, []);
    this.listeners.get(key).push(fn);
  }

  once(method, sessionId) {
    const key = `${sessionId || ''}:${method}`;
    if (!this.listeners.has(key)) this.listeners.set(key, []);
    const list = this.listeners.get(key);
    return new Promise(resolvePromise => {
      const fn = params => { list.splice(list.indexOf(fn), 1); resolvePromise(params); };
      list.push(fn);
    });
  }

  close() { this.ws.close(); }
}

class Page {
  constructor(cdp, sessionId) {
    this.cdp = cdp;
    this.sessionId = sessionId;
    this.errors = [];
    cdp.on('Runtime.exceptionThrown', sessionId, ({ exceptionDetails: d }) => {
      const text = d.exception?.description || d.text;
      this.errors.push(`${text}${d.url ? ` (${d.url}:${d.lineNumber})` : ''}`);
    });
    cdp.on('Runtime.consoleAPICalled', sessionId, ({ type, args }) => {
      if (type !== 'error') return;
      this.errors.push(`console.error: ${args.map(a => a.value ?? a.description ?? '').join(' ')}`);
    });
  }

  takeErrors() { const list = this.errors; this.errors = []; return list; }

  takeViolations() { return this.eval('(window.__cspViolations || []).splice(0)'); }

  send(method, params) { return this.cdp.send(method, params, this.sessionId); }

  async eval(expression, awaitPromise = false) {
    const { result, exceptionDetails } = await this.send('Runtime.evaluate',
      { expression, awaitPromise, returnByValue: true });
    if (exceptionDetails) {
      throw new Error(exceptionDetails.exception?.description || exceptionDetails.text);
    }
    return result.value;
  }

  settle() { return this.eval(SETTLE(this.quiet), true); }

  async navigate(url) {
    const loaded = this.cdp.once('Page.loadEventFired', this.sessionId);
    await this.send('Page.navigate', { url });
    await loaded;
  }

  async reload() {
    const loaded = this.cdp.once('Page.loadEventFired', this.sessionId);
    await this.send('Page.reload');
    await loaded;
  }

  // A page zoom z as a browser makes it: one CSS pixel is z screen pixels,
  // so the page is the screen's width ÷ z CSS px wide
  metrics({ width, height }) {
    const z = this.pageZoom || 1, phone = width < 768;
    return this.send('Emulation.setDeviceMetricsOverride',
      { width: Math.round(width / z), height: Math.round(height / z), deviceScaleFactor: (phone ? 2 : 1) * z,
        mobile: phone });
  }

  async setViewport(vp) {
    await this.metrics(vp);
    await this.send('Emulation.setTouchEmulationEnabled', { enabled: vp.width < 768 });
  }

  async shoot(file, vp, fullPage) {
    let height = vp.height;
    if (fullPage) {
      const scrollHeight = await this.eval('document.documentElement.scrollHeight');
      height = Math.min(Math.max(Math.ceil(scrollHeight * (this.pageZoom || 1)), vp.height), 6000);
    }
    if (height !== vp.height) await this.metrics({ width: vp.width, height });
    await this.eval(IMAGES_READY, true);
    await this.eval(TWO_FRAMES, true);
    const { data } = await this.send('Page.captureScreenshot', { format: 'png' });
    writeFileSync(file, Buffer.from(data, 'base64'));
    if (height !== vp.height) await this.metrics(vp);
  }
}

const slugOf = route => route.replace(/\//g, '_');

const TYPES = { css: 'text/css', js: 'text/javascript', html: 'text/html', svg: 'image/svg+xml', png: 'image/png',
                woff2: 'font/woff2', json: 'application/json', webmanifest: 'application/manifest+json' };

// The page's /static/ files from a directory, every other request the node's
async function serveStatic(page, origin, dir) {
  const answer = async (requestId, url) => {
    const path = decodeURIComponent(new URL(url).pathname.slice('/static/'.length));
    const file = join(dir, path);
    if (!file.startsWith(dir + '/') || !existsSync(file) || !statSync(file).isFile()) {
      await page.send('Fetch.continueRequest', { requestId });
      return;
    }
    await page.send('Fetch.fulfillRequest', {
      requestId, responseCode: 200, body: readFileSync(file).toString('base64'),
      responseHeaders: [{ name: 'Content-Type', value: TYPES[path.split('.').pop()] || 'application/octet-stream' },
                        { name: 'Cache-Control', value: 'no-store' }],
    });
  };
  page.cdp.on('Fetch.requestPaused', page.sessionId, ({ requestId, request }) => {
    answer(requestId, request.url).catch(async e => {
      console.error(`--static could not answer ${request.url}: ${e.message}`);
      process.exitCode = 1;
      await page.send('Fetch.failRequest', { requestId, errorReason: 'Failed' });
    });
  });
  await page.send('Fetch.enable', { patterns: [{ urlPattern: `${origin.replace(/\/+$/, '')}/static/*` }] });
}

async function shootRoute(page, route, vp, out) {
  const [base, overlay] = route.split('+');
  const file = join(out, `${slugOf(route)}@${vp.width}x${vp.height}.png`);
  await page.eval(GO_TO(base), true);
  let ms = await page.settle();
  if (overlay) {
    const ov = OVERLAYS[overlay];
    if (!ov) throw new Error(`unknown overlay +${overlay} in ${route}`);
    if (!(await page.eval(ov.needs))) return { route, vp, note: `skipped — ${overlay} not available` };
    await page.eval(ov.open);
    ms += await page.settle();
  }
  if (page.inject) {
    await page.eval(page.inject, true);
    ms += await page.settle();
  }
  if (page.textZoom) await page.eval(TEXT_ZOOM(page.textZoom));
  let overflow = null;
  if (page.boxes || page.overflow) {
    await page.eval(IMAGES_READY, true);
    await page.eval(TWO_FRAMES, true);
    if (page.boxes) {
      writeFileSync(file.replace(/\.png$/, '.boxes.json'),
                    JSON.stringify({ ...(await page.eval(BOXES)), textZoom: page.textZoom || 1,
                                     pageZoom: page.pageZoom || 1 }));
    }
    if (page.overflow) overflow = await page.eval(OVERFLOW);
  }
  await page.shoot(file, vp, !overlay && !page.viewport);
  if (overlay) {
    await page.eval(OVERLAYS[overlay].close);
    await page.settle();
  }
  return { route, vp, ms, errors: page.takeErrors(), overflow };
}

// Each finding once per screen: a list's hundred rows cut alike say it once, with their count
function overflowReport(results) {
  const lines = [];
  for (const r of results) {
    const o = r.overflow;
    if (!o || (!o.sideways && !o.past.length && !o.cut.length)) continue;
    lines.push(`## ${r.route} @ ${r.vp.width}x${r.vp.height}`);
    if (o.sideways) lines.push(`the page scrolls sideways: ${o.sideways} px wide in ${o.vw}`);
    const group = (list, say) => {
      const seen = new Map();
      for (const f of list) {
        const key = say(f).replace(/"[^"]*"$/, '');
        if (seen.has(key)) seen.get(key).n++;
        else seen.set(key, { f, n: 1 });
      }
      for (const { f, n } of seen.values()) lines.push(`${say(f)}${n > 1 ? `  (×${n})` : ''}`);
    };
    group(o.past, f => `past the edge  ${f.el}  ${f.left}…${f.right}  "${f.text}"`);
    group(o.cut, f => `${f.how.padEnd(11)}  ${f.el}  needs ${f.needs} has ${f.has}  "${f.text}"`);
    lines.push('');
  }
  return lines.join('\n');
}

// The phone design as one picture: the wider frame is the 360 frame times
// the widths' ratio k — its root, and every box's size, font and place in
// the box around it. A box's place is read within its parent's, so a kept
// hairline's unscaled pixel never adds up down a list; a box placed
// otherwise has a cause of its own (a raw px margin, a gap), as does one
// sized otherwise (a raw px, an attribute, a wrap).
function proportion(dirA, dirB, tolerance) {
  if (!Number.isFinite(tolerance) || tolerance < 0) throw new Error(`--tolerance: not a length in px`);
  const shotsIn = dir => {
    const bySlug = new Map();
    for (const f of readdirSync(dir).filter(f => f.endsWith('.boxes.json')).sort()) {
      const slug = f.replace(/@\d+x\d+\.boxes\.json$/, '');
      if (bySlug.has(slug)) throw new Error(`${dir}: ${slug} at two widths — one width a folder`);
      bySlug.set(slug, f);
    }
    if (!bySlug.size) throw new Error(`${dir}: no .boxes.json — shoot it with --boxes`);
    return bySlug;
  };
  const mine = shotsIn(dirA), others = shotsIn(dirB);
  let failing = 0;
  for (const [slug, file] of mine) {
    const other = others.get(slug);
    if (!other) { console.log(`MISSING  ${slug} in ${dirB}`); failing++; continue; }
    const a = JSON.parse(readFileSync(join(dirA, file), 'utf8'));
    const b = JSON.parse(readFileSync(join(dirB, other), 'utf8'));
    const pageA = a.pageZoom || 1, pageB = b.pageZoom || 1;
    if (pageA !== pageB) {
      // A page zoom is the person's: the text on the screen (the root × the
      // zoom) must grow with it, never be undone by a root that follows the
      // narrower CSS width
      const seen = [a.root * pageA, b.root * pageB];
      // grown by more than a rounding: a hundredth
      const works = pageB > pageA ? seen[1] > seen[0] * 1.01 : seen[1] < seen[0] / 1.01;
      if (!works) failing++;
      console.log(`${works ? 'zoom works ' : 'ZOOM UNDONE'}  ${slug}  page zoom ${pageA} → ${pageB}: the root on `
        + `the screen ${seen[0].toFixed(2)} → ${seen[1].toFixed(2)} px (×${(seen[1] / seen[0]).toFixed(3)})`);
      continue;
    }
    const zoomA = a.textZoom || 1, zoomB = b.textZoom || 1;
    if (a.vw === b.vw && zoomA === zoomB) throw new Error(`${slug}: both at ${a.vw} wide, text ×${zoomA} — nothing differs`);
    const k = b.vw / a.vw;
    const rootOff = Math.abs(b.root / a.root - k) > 1e-3;
    const causes = [];
    let compared = 0, onlyA = 0, worst = 0;
    const within = (boxes, parent, x, y) => (parent && boxes[parent] ? [x - boxes[parent][0], y - boxes[parent][1]] : [x, y]);
    for (const [key, [x, y, w, h, font, label, parent]] of Object.entries(a.boxes)) {
      const box = b.boxes[key];
      if (!box) { onlyA++; continue; }
      compared++;
      const [x2, y2, w2, h2, font2, , parent2] = box;
      const [px, py] = within(a.boxes, parent, x, y), [px2, py2] = within(b.boxes, parent2, x2, y2);
      const off = { size: Math.max(Math.abs(w2 - w * k), Math.abs(h2 - h * k)),
                    place: parent === parent2 ? Math.max(Math.abs(px2 - px * k), Math.abs(py2 - py * k)) : Infinity,
                    font: Math.abs(font2 - font * k) };
      worst = Math.max(worst, off.size, off.place);
      const how = off.size > tolerance ? 'sized' : off.place > tolerance ? 'placed' : off.font > 0.1 ? 'font' : '';
      if (how) causes.push({ key, label, how, off: Math.max(off.size, off.place === Infinity ? 0 : off.place, off.font),
                             a: how === 'font' ? [font] : how === 'placed' ? [px, py] : [w, h],
                             b: how === 'font' ? [font2] : how === 'placed' ? [px2, py2] : [w2, h2] });
    }
    const onlyB = Object.keys(b.boxes).filter(key => !(key in a.boxes)).length;
    const ok = !rootOff && !causes.length && !onlyA && !onlyB;
    if (!ok) failing++;
    const count = how => causes.filter(c => c.how === how).length;
    console.log(`${ok ? 'one picture' : 'DIFFERS    '}  ${slug}  ×${k.toFixed(4)}`
      + `${zoomA !== zoomB ? ` (text zoom ${zoomA} → ${zoomB})` : ''} (root ${a.root} → ${b.root}`
      + `${rootOff ? `, not ×${k.toFixed(4)}` : ''}): ${compared} boxes, ${count('sized')} sized otherwise, `
      + `${count('placed')} placed otherwise, ${count('font')} with another font size, the worst off by ${worst.toFixed(2)} px`
      + `${onlyA || onlyB ? `, ${onlyA} only at ${a.vw}, ${onlyB} only at ${b.vw}` : ''}`);
    causes.sort((p, q) => q.off - p.off);
    const f = v => v.map(n => +n.toFixed(1)).join(',');
    for (const c of causes.slice(0, 25)) {
      console.log(`    ${c.how.padEnd(6)} ${c.label}  ${a.vw}: ${f(c.a)}  ${b.vw}: ${f(c.b)}  want ${f(c.a.map(n => n * k))}  (${c.key})`);
    }
    if (causes.length > 25) console.log(`    … ${causes.length - 25} more`);
  }
  console.log(`${mine.size} screens, ${failing} failing (tolerance ${tolerance} px; a font 0.1 px)`);
  process.exitCode = failing ? 1 : 0;
}

function writeContactSheet(out, routes, widths, artboards) {
  const cell = (dir, file) => (existsSync(join(dir, file))
    ? `<td><a href="${file}"><img src="${file}" loading="lazy"></a></td>`
    : '<td class="missing">—</td>');
  const head = widths.map(vp => `<th>${vp.width}×${vp.height}</th>`).join('');
  const rows = routes.map(route => {
    const slug = slugOf(route);
    const shots = widths.map(vp => cell(out, `${slug}@${vp.width}x${vp.height}.png`)).join('');
    const refs = artboards
      ? widths.map(vp => {
          const file = `${slug}@${vp.width}.png`;
          return existsSync(join(artboards, file))
            ? `<td class="ref"><img src="${join(resolve(artboards), file)}" loading="lazy"></td>`
            : '<td class="ref missing">—</td>';
        }).join('')
      : '';
    return `<tr><th>${route}</th>${shots}${refs}</tr>`;
  }).join('\n');
  const refHead = artboards ? widths.map(vp => `<th class="ref">artboard ${vp.width}</th>`).join('') : '';
  writeFileSync(join(out, 'index.html'), `<!doctype html>
<meta charset="utf-8">
<title>Sautium UI shots</title>
<style>
  body { margin: 16px; background: #111; color: #ddd; font: 13px system-ui, sans-serif; }
  table { border-collapse: collapse; }
  th, td { border: 1px solid #333; padding: 6px; vertical-align: top; text-align: left; }
  th.ref, td.ref { background: #1a1a1a; }
  img { display: block; max-width: 480px; max-height: 720px; object-fit: contain; object-position: top; }
  .missing { color: #666; text-align: center; }
</style>
<table><tr><th>route</th>${head}${refHead}</tr>
${rows}
</table>
`);
}

// Minimal PNG reader for Chrome's own output (8-bit RGB/RGBA, no interlace).
function decodePng(buf) {
  let pos = 8, width = 0, height = 0, channels = 0;
  const idat = [];
  while (pos < buf.length) {
    const len = buf.readUInt32BE(pos), type = buf.toString('ascii', pos + 4, pos + 8);
    const data = buf.subarray(pos + 8, pos + 8 + len);
    if (type === 'IHDR') {
      width = data.readUInt32BE(0); height = data.readUInt32BE(4);
      const depth = data[8], colour = data[9];
      if (depth !== 8 || data[12] !== 0) throw new Error(`unsupported PNG (depth ${depth}, interlace ${data[12]})`);
      channels = { 0: 1, 2: 3, 4: 2, 6: 4 }[colour];
    } else if (type === 'IDAT') idat.push(data);
    pos += 12 + len;
  }
  const raw = inflateSync(Buffer.concat(idat));
  const stride = width * channels, px = Buffer.alloc(stride * height);
  for (let y = 0; y < height; y++) {
    const filter = raw[y * (stride + 1)], src = y * (stride + 1) + 1, dst = y * stride;
    for (let x = 0; x < stride; x++) {
      const a = x >= channels ? px[dst + x - channels] : 0;
      const b = y > 0 ? px[dst - stride + x] : 0;
      const c = (x >= channels && y > 0) ? px[dst - stride + x - channels] : 0;
      let v = raw[src + x];
      if (filter === 1) v += a;
      else if (filter === 2) v += b;
      else if (filter === 3) v += (a + b) >> 1;
      else if (filter === 4) { const p = a + b - c, pa = Math.abs(p - a), pb = Math.abs(p - b), pc = Math.abs(p - c); v += (pa <= pb && pa <= pc) ? a : (pb <= pc ? b : c); }
      px[dst + x] = v & 255;
    }
  }
  return { width, height, channels, px };
}

function pixelDiff(a, b) {
  if (a.width !== b.width || a.height !== b.height) return { size: `${a.width}x${a.height} vs ${b.width}x${b.height}` };
  const ch = Math.min(a.channels, b.channels);
  let count = 0, x0 = Infinity, y0 = Infinity, x1 = -1, y1 = -1;
  for (let y = 0; y < a.height; y++) {
    for (let x = 0; x < a.width; x++) {
      const ia = (y * a.width + x) * a.channels, ib = (y * b.width + x) * b.channels;
      let differs = false;
      for (let c = 0; c < ch; c++) if (a.px[ia + c] !== b.px[ib + c]) { differs = true; break; }
      if (!differs) continue;
      count++;
      if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y;
    }
  }
  return { count, box: count ? `x ${x0}–${x1}, y ${y0}–${y1}` : '' };
}

function compare(dirA, dirB) {
  const files = readdirSync(dirA).filter(f => f.endsWith('.png')).sort();
  let differing = 0;
  for (const file of files) {
    const other = join(dirB, file);
    if (!existsSync(other)) { console.log(`MISSING  ${file}`); differing++; continue; }
    const bufA = readFileSync(join(dirA, file)), bufB = readFileSync(other);
    if (bufA.equals(bufB)) { console.log(`same     ${file}`); continue; }
    const d = pixelDiff(decodePng(bufA), decodePng(bufB));
    if (d.size) { console.log(`DIFF     ${file}  size ${d.size}`); differing++; continue; }
    if (!d.count) { console.log(`same     ${file}  (bytes differ, pixels equal)`); continue; }
    differing++;
    console.log(`DIFF     ${file}  ${d.count} px  ${d.box}`);
  }
  console.log(`${files.length} compared, ${differing} differ`);
  process.exitCode = differing ? 1 : 0;
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  if (opts.compare) return compare(...opts.compare);
  if (opts.proportion) return proportion(...opts.proportion, Number(opts.tolerance));

  const widths = opts.widths.split(',').map(s => {
    const [width, height] = s.split('x').map(Number);
    return { width, height };
  });
  const routes = opts.routes.split(',').filter(Boolean);
  for (const pair of opts.ids.split(',').filter(Boolean)) {
    const [kind, id] = pair.split('=');
    routes.push(`home/${kind}/${id}`);
  }
  const token = opts.token || deriveToken();
  const chromePath = opts.chrome || findChrome();
  const out = resolve(opts.out);
  mkdirSync(out, { recursive: true });

  const { proc, wsUrl, userData } = await launchChrome(chromePath, opts.libs);
  const cdp = await Cdp.connect(wsUrl);
  const results = [];
  try {
    const { targetId } = await cdp.send('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await cdp.send('Target.attachToTarget', { targetId, flatten: true });
    const page = new Page(cdp, sessionId);
    page.quiet = Number(opts.quiet);
    page.inject = opts.inject ? readFileSync(resolve(opts.inject), 'utf8') : '';
    page.viewport = opts.viewport;
    page.boxes = opts.boxes;
    page.overflow = opts.overflow;
    page.textZoom = opts['text-zoom'] ? Number(opts['text-zoom']) : 0;
    page.pageZoom = opts['page-zoom'] ? Number(opts['page-zoom']) : 0;
    await page.send('Page.enable');
    await page.send('Runtime.enable');
    await page.send('Page.addScriptToEvaluateOnNewDocument', { source: CSP_WATCH });
    if (opts.static) await serveStatic(page, opts.url, resolve(opts.static));
    for (const vp of widths) {
      await page.setViewport(vp);
      await page.navigate(`${opts.url}/`);
      await page.settle();
      results.push({ route: '(first load)', vp, note: 'no shot', violations: await page.takeViolations() });
      await page.eval(`localStorage.setItem(${JSON.stringify(TOKEN_KEY)}, ${JSON.stringify(token)})`);
      await page.reload();
      await page.settle();
      page.takeErrors();
      results.push({ route: '(signed in)', vp, note: 'no shot', violations: await page.takeViolations() });
      for (const route of routes) {
        const result = await shootRoute(page, route, vp, out);
        result.violations = await page.takeViolations();
        results.push(result);
        const errs = result.errors?.length ? `  !! ${result.errors.length} js error(s)` : '';
        const csp = result.violations.length ? `  !! ${result.violations.length} CSP violation(s)` : '';
        const o = result.overflow;
        const fit = o && (o.sideways || o.past.length || o.cut.length)
          ? `  ${o.sideways ? 'scrolls sideways, ' : ''}${o.past.length} past the edge, ${o.cut.length} cut` : '';
        console.log(`${vp.width}x${vp.height}  ${route.padEnd(28)} ${result.note || `${result.ms} ms`}${errs}${csp}${fit}`);
      }
      // What the document meets once the last route has settled again: the
      // next width's navigation drops it with the document
      await page.settle();
      results.push({ route: '(after the last route)', vp, note: 'no shot', violations: await page.takeViolations() });
    }
  } finally {
    cdp.close();
    const exited = new Promise(resolvePromise => proc.once('exit', resolvePromise));
    proc.kill();
    await exited;
    try {
      rmSync(userData, { recursive: true, force: true, maxRetries: 50, retryDelay: 200 });
    } catch (err) {
      // Chrome's renderers can outlive the browser process by a moment;
      // a leftover profile in the temp dir is not worth failing the run.
      console.warn(`profile dir not removed: ${userData} (${err.code})`);
    }
  }
  writeContactSheet(out, routes, widths, opts.artboards);
  const errorLog = results.filter(r => r.errors?.length)
    .map(r => `## ${r.route} @ ${r.vp.width}x${r.vp.height}\n${r.errors.join('\n')}\n`).join('\n');
  writeFileSync(join(out, 'errors.log'), errorLog);
  const cspLog = results.filter(r => r.violations?.length)
    .map(r => `## ${r.route} @ ${r.vp.width}x${r.vp.height}\n${r.violations.join('\n')}\n`).join('\n');
  writeFileSync(join(out, 'csp.log'), cspLog);
  if (opts.overflow) writeFileSync(join(out, 'overflow.log'), overflowReport(results));
  console.log(`${results.filter(r => !r.note).length} shots in ${out} — open ${join(out, 'index.html')}`
    + (errorLog ? `\nJS errors were thrown — see ${join(out, 'errors.log')}` : '\nno JS errors')
    + (cspLog ? `\nthe Content-Security-Policy was violated — see ${join(out, 'csp.log')}`
      : '\nno Content-Security-Policy violation'));
}

// Importable as a library for ad-hoc probes (the CDP plumbing, Chrome
// launch, token derivation); runs the CLI only when executed directly.
export { Cdp, Page, launchChrome, findChrome, deriveToken, GO_TO, IMAGES_READY, TWO_FRAMES, CSP_WATCH, decodePng, pixelDiff,
         BOXES, OVERFLOW, TEXT_ZOOM };

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch(err => { console.error(err.stack || err); process.exit(1); });
}
