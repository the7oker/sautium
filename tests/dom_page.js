/* A page under Node for app-shell's sheets (BACKLOG B-242): just enough DOM to
 * run a sheet's object as written — markup parsed into elements, the
 * selectors the shell uses, events with their capture, target and bubble
 * phases, and a finger the way a touch browser delivers it — and to watch what
 * it does. Not a browser: no layout (a box is whatever a test gives
 * `_rect`), no stylesheet (the touch-action a finger meets is the list of
 * selectors the test reads out of style.css), no timers. A test cuts the
 * shell's code it runs and evaluates it with this page's `window` and
 * `document` as its globals (tests/test_sheet_drag_js.py). */
'use strict';

const VOID = new Set(['area', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr']);
const ENTITIES = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ' };
const decode = s => s.replace(/&(#x[0-9a-f]+|#\d+|\w+);/gi, (m, e) =>
  e[0] !== '#' ? (ENTITIES[e] ?? m) : String.fromCodePoint(e[1] === 'x' || e[1] === 'X' ? parseInt(e.slice(2), 16) : +e.slice(1)));

class Ev {
  constructor(type, init = {}) {
    Object.assign(this, init);
    this.type = type;
    this.bubbles = !!init.bubbles;
    this.cancelable = !!init.cancelable;
    this.defaultPrevented = false;
    this.timeStamp = init.timeStamp ?? 0;
    this._stopped = false;
    this._passive = false;
  }
  preventDefault() { if (this.cancelable && !this._passive) this.defaultPrevented = true; }
  stopPropagation() { this._stopped = true; }
  stopImmediatePropagation() { this._stopped = true; this._now = true; }
}

class Target {
  constructor() { this._on = new Map(); }
  addEventListener(type, fn, opts) {
    const capture = typeof opts === 'boolean' ? opts : !!(opts && opts.capture);
    const passive = !!(opts && typeof opts === 'object' && opts.passive);
    if (!this._on.has(type)) this._on.set(type, []);
    this._on.get(type).push({ fn, capture, passive, once: !!(opts && opts.once) });
  }
  removeEventListener(type, fn, opts) {
    const capture = typeof opts === 'boolean' ? opts : !!(opts && opts.capture);
    const list = this._on.get(type) || [];
    const at = list.findIndex(l => l.fn === fn && l.capture === capture);
    if (at >= 0) list.splice(at, 1);
  }
  _fire(ev, phase) {
    for (const l of [...(this._on.get(ev.type) || [])]) {
      if (phase === 'capture' && !l.capture) continue;
      if (phase === 'bubble' && l.capture) continue;
      if (l.once) this.removeEventListener(ev.type, l.fn, l.capture);
      ev.currentTarget = this;
      ev._passive = l.passive;
      l.fn.call(this, ev);
      ev._passive = false;
      if (ev._now) break;
    }
  }
  dispatchEvent(ev) {
    ev.target = this;
    const path = [];
    for (let n = this.parentNode; n; n = n.parentNode || (n === n.ownerDocument ? n.defaultView : null)) path.push(n);
    for (const n of path.slice().reverse()) { n._fire(ev, 'capture'); if (ev._stopped) return !ev.defaultPrevented; }
    this._fire(ev, 'capture');                       // at the target its capturing listeners first, as browsers do
    if (!ev._now) this._fire(ev, 'bubble');
    if (ev.bubbles) for (const n of path) { if (ev._stopped) break; n._fire(ev, 'bubble'); }
    return !ev.defaultPrevented;
  }
}

class Node_ extends Target {
  constructor(doc) { super(); this.ownerDocument = doc; this.parentNode = null; this.childNodes = []; }
  get nextElementSibling() { const sibs = this.parentNode ? this.parentNode.children : []; return sibs[sibs.indexOf(this) + 1] || null; }
  get parentElement() { return this.parentNode instanceof Element ? this.parentNode : null; }
  get children() { return this.childNodes.filter(n => n instanceof Element); }
  get firstElementChild() { return this.children[0] || null; }
  appendChild(n) {
    if (n instanceof Fragment) { for (const c of [...n.childNodes]) this.appendChild(c); return n; }
    if (n.parentNode) n.remove();
    n.parentNode = this;
    this.childNodes.push(n);
    return n;
  }
  insertBefore(n, at) {
    const after = at ? this.childNodes.slice(this.childNodes.indexOf(at)) : [];
    this.appendChild(n);
    for (const c of after) if (c !== n) this.appendChild(c);
    return n;
  }
  append(...ns) { for (const n of ns) this.appendChild(typeof n === 'string' ? new Text(this.ownerDocument, n) : n); }
  replaceWith(n) { this.parentNode.insertBefore(n, this); this.remove(); }
  replaceChildren(...ns) { for (const c of [...this.childNodes]) c.remove(); this.append(...ns); }
  remove() {
    if (!this.parentNode) return;
    const sibs = this.parentNode.childNodes;
    sibs.splice(sibs.indexOf(this), 1);
    this.parentNode = null;
  }
  contains(n) { for (; n; n = n.parentNode) if (n === this) return true; return false; }
  get isConnected() { return this.ownerDocument.contains(this); }
  get textContent() { return this.childNodes.map(n => n.textContent).join(''); }
  set textContent(v) { this.replaceChildren(); if (v !== '' && v != null) this.append(String(v)); }
  *_descendants() { for (const c of this.children) { yield c; yield* c._descendants(); } }
  querySelectorAll(sel) { const s = parseSelector(sel); return [...this._descendants()].filter(e => matchesList(e, s)); }
  querySelector(sel) { const s = parseSelector(sel); for (const e of this._descendants()) if (matchesList(e, s)) return e; return null; }
  getElementById(id) { for (const e of this._descendants()) if (e.id === id) return e; return null; }
}

class Text extends Node_ {
  constructor(doc, data) { super(doc); this.data = data; }
  get textContent() { return this.data; }
  set textContent(v) { this.data = String(v); }
}

class Fragment extends Node_ {}

class Style {
  constructor() { this._props = new Map(); }
  setProperty(k, v) { this._props.set(k, String(v)); }
  getPropertyValue(k) { return this._props.get(k) || ''; }
  removeProperty(k) { this._props.delete(k); }
}

class ClassList {
  constructor(el) { this.el = el; }
  _all() { return (this.el.getAttribute('class') || '').split(/\s+/).filter(Boolean); }
  _set(list) { this.el.setAttribute('class', list.join(' ')); }
  contains(c) { return this._all().includes(c); }
  add(...cs) { const all = this._all(); for (const c of cs) if (!all.includes(c)) all.push(c); this._set(all); }
  remove(...cs) { this._set(this._all().filter(c => !cs.includes(c))); }
  toggle(c, on) { const want = on === undefined ? !this.contains(c) : !!on; want ? this.add(c) : this.remove(c); return want; }
}

class Element extends Node_ {
  constructor(doc, tag) {
    super(doc);
    this.localName = tag.toLowerCase();
    this.tagName = this.localName.toUpperCase();
    this.attributes = new Map();
    this.style = new Style();
    this.classList = new ClassList(this);
    this.scrollTop = 0;
    this._rect = null;
    this._captures = new Set();
    this.dataset = new Proxy({}, {
      get: (_, k) => typeof k === 'string' ? this.getAttribute('data-' + k.replace(/[A-Z]/g, c => '-' + c.toLowerCase())) ?? undefined : undefined,
      set: (_, k, v) => { this.setAttribute('data-' + k.replace(/[A-Z]/g, c => '-' + c.toLowerCase()), v); return true; },
      deleteProperty: (_, k) => { this.removeAttribute('data-' + k.replace(/[A-Z]/g, c => '-' + c.toLowerCase())); return true; },
    });
  }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  hasAttribute(k) { return this.attributes.has(k); }
  removeAttribute(k) { this.attributes.delete(k); }
  toggleAttribute(k, on) { const want = on === undefined ? !this.hasAttribute(k) : !!on; want ? this.setAttribute(k, '') : this.removeAttribute(k); return want; }
  get id() { return this.getAttribute('id') || ''; }
  set id(v) { this.setAttribute('id', v); }
  get className() { return this.getAttribute('class') || ''; }
  set className(v) { this.setAttribute('class', v); }
  get hidden() { return this.hasAttribute('hidden'); }
  set hidden(v) { this.toggleAttribute('hidden', !!v); }
  get disabled() { return this.hasAttribute('disabled'); }
  set disabled(v) { this.toggleAttribute('disabled', !!v); }
  // a field's: the text typed (a test sets it), else the one its markup gives it
  get value() {
    if (this._value !== undefined) return this._value;
    if (this.localName === 'textarea') return this.textContent;
    if (this.localName !== 'select') return this.getAttribute('value') ?? '';
    const options = this.querySelectorAll('option'), chosen = options.find(o => o.hasAttribute('selected')) || options[0];
    return chosen ? chosen.value : '';
  }
  set value(v) { this._value = String(v); }
  set innerHTML(html) { this.replaceChildren(); this.appendChild(parse(this.ownerDocument, String(html))); }
  get innerHTML() { return this.childNodes.map(serialize).join(''); }
  get outerHTML() { return serialize(this); }
  matches(sel) { return matchesList(this, parseSelector(sel)); }
  closest(sel) { const s = parseSelector(sel); for (let e = this; e; e = e.parentElement) if (matchesList(e, s)) return e; return null; }
  setPointerCapture(id) {
    const fingers = this.ownerDocument._fingers;
    if (!fingers.has(id)) throw new Error(`NotFoundError: no active pointer ${id}`);
    fingers.get(id).capture = this;
  }
  releasePointerCapture(id) { const f = this.ownerDocument._fingers.get(id); if (f && f.capture === this) f.capture = null; }
  hasPointerCapture(id) { const f = this.ownerDocument._fingers.get(id); return !!f && f.capture === this; }
  getBoundingClientRect() {
    const r = { x: 0, y: 0, width: 0, height: 0, ...(this._rect || {}) };
    return { ...r, top: r.y, left: r.x, right: r.x + r.width, bottom: r.y + r.height };
  }
  getAnimations(opts) { return this.ownerDocument._animations(this, opts || {}); }
  click() { if (!this.disabled) this.dispatchEvent(new Ev('click', { bubbles: true, cancelable: true, detail: 1 })); }
  focus() {}
  blur() {}
}

function serialize(n) {
  if (n instanceof Text) return n.data.replace(/&/g, '&amp;').replace(/</g, '&lt;');
  const attrs = [...n.attributes].map(([k, v]) => v === '' ? ` ${k}` : ` ${k}="${v.replace(/"/g, '&quot;')}"`).join('');
  return VOID.has(n.localName) ? `<${n.localName}${attrs}>` : `<${n.localName}${attrs}>${n.innerHTML}</${n.localName}>`;
}

function parse(doc, html) {
  const root = new Fragment(doc);
  const stack = [root];
  const re = /<!--[\s\S]*?-->|<\/([\w-]+)\s*>|<([\w-]+)((?:\s+[^\s"'>\/=]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'>]+))?)*)\s*(\/?)>|([^<]+|<)/g;
  for (let m; (m = re.exec(html));) {
    const [, close, open, attrs, selfClose, text] = m;
    const top = stack[stack.length - 1];
    if (text !== undefined) top.appendChild(new Text(doc, decode(text)));
    else if (close) {
      const at = stack.map(n => n.localName).lastIndexOf(close.toLowerCase());
      if (at > 0) stack.length = at;
    } else if (open) {
      const el = new Element(doc, open);
      for (const a of attrs.matchAll(/([^\s"'>\/=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g)) {
        el.setAttribute(a[1].toLowerCase(), decode(a[2] ?? a[3] ?? a[4] ?? ''));
      }
      top.appendChild(el);
      if (!selfClose && !VOID.has(el.localName)) stack.push(el);
    }
  }
  return root;
}

// Selectors: lists of complex selectors of compounds (tag, #id, .class,
// [attr], [attr=v], [attr~=v], :not(compound)) joined by descendant or child
// combinators — what the shell's sheets ask.
function parseCompound(src) {
  const c = { tag: null, id: null, classes: [], attrs: [], nots: [] };
  const re = /^(\*|[\w-]+)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:([~|^$*]?=)(?:"([^"]*)"|'([^']*)'|([^\]]+)))?\]|:not\(([^()]*)\)/y;
  let at = 0;
  while (at < src.length) {
    re.lastIndex = at;
    const m = re.exec(src);
    if (!m || m.index !== at) throw new Error(`selector not handled by the page: ${src}`);
    if (m[1]) c.tag = m[1] === '*' ? null : m[1].toLowerCase();
    else if (m[2]) c.id = m[2];
    else if (m[3]) c.classes.push(m[3]);
    else if (m[4]) c.attrs.push({ name: m[4], op: m[5], value: m[6] ?? m[7] ?? m[8] });
    else c.nots.push(parseCompound(m[9].trim()));
    at = re.lastIndex;
  }
  return c;
}
const cache = new Map();
function parseSelector(sel) {
  if (cache.has(sel)) return cache.get(sel);
  const list = sel.split(',').map(part => {
    const tokens = part.trim().replace(/\s*>\s*/g, ' > ').split(/\s+/);
    const steps = [];
    let comb = ' ';
    for (const t of tokens) {
      if (t === '>') { comb = '>'; continue; }
      steps.push({ comb, compound: parseCompound(t) });
      comb = ' ';
    }
    return steps;
  });
  cache.set(sel, list);
  return list;
}
function matchesCompound(e, c) {
  if (c.tag && e.localName !== c.tag) return false;
  if (c.id && e.id !== c.id) return false;
  for (const k of c.classes) if (!e.classList.contains(k)) return false;
  for (const a of c.attrs) {
    const v = e.getAttribute(a.name);
    if (v === null) return false;
    if (a.op === '=' && v !== a.value) return false;
    if (a.op === '~=' && !v.split(/\s+/).includes(a.value)) return false;
  }
  for (const n of c.nots) if (matchesCompound(e, n)) return false;
  return true;
}
function matchesSteps(e, steps, i) {
  if (!matchesCompound(e, steps[i].compound)) return false;
  if (i === 0) return true;
  if (steps[i].comb === '>') return !!e.parentElement && matchesSteps(e.parentElement, steps, i - 1);
  for (let p = e.parentElement; p; p = p.parentElement) if (matchesSteps(p, steps, i - 1)) return true;
  return false;
}
const matchesList = (e, list) => list.some(steps => matchesSteps(e, steps, steps.length - 1));

class Document extends Node_ {
  constructor(window) {
    super(null);
    this.ownerDocument = this;
    this.defaultView = window;
    this.documentElement = new Element(this, 'html');
    this.appendChild(this.documentElement);
    this.body = new Element(this, 'body');
    this.documentElement.appendChild(this.body);
    this._fingers = new Map();
    this.animations = null;      // (element, opts) => the CSS transitions it runs, as getAnimations lists them
  }
  _animations(el, opts) { return this.animations ? this.animations(el, opts) : []; }
  createElement(tag) { return new Element(this, tag); }
  createTextNode(t) { return new Text(this, t); }
  createDocumentFragment() { return new Fragment(this); }
}

class Window extends Target {
  constructor({ innerWidth = 360, innerHeight = 800 } = {}) {
    super();
    this.innerWidth = innerWidth;
    this.innerHeight = innerHeight;
    this.document = new Document(this);
  }
}

/* A finger (or a pen) as Chrome and WebKit deliver one: pointerdown, then
 * touchstart, at the element under it; every move a pointermove — to the
 * element holding the pointer's capture, implicitly the one it landed on —
 * then a cancelable touchmove at the landing element. A touchmove nobody
 * prevented, once the finger is past the browser's pan slop on an element
 * whose touch-action allows a pan, starts the browser's own pan: a
 * pointercancel, then no pointer events, and the nearest scroller (the
 * test's `_scrollMax` marks one) scrolls with the finger.
 *   `panNone`: the selectors with touch-action none; `slop`: px. */
function finger(window, target, x, y, { id = 1, type = 'touch', t = 0, panNone = [], slop = 8 } = {}) {
  const doc = window.document;
  const state = { capture: target, x0: x, y0: y, x, y, t, far: 0, panning: false, ended: false };
  doc._fingers.set(id, state);
  const pointer = (kind, at) => {
    const ev = new Ev(kind, { bubbles: true, cancelable: kind !== 'pointercancel', pointerId: id, pointerType: type,
                              isPrimary: true, button: kind === 'pointermove' ? -1 : 0, clientX: state.x, clientY: state.y,
                              timeStamp: state.t });
    (at || state.capture || target).dispatchEvent(ev);
    return ev;
  };
  const touch = kind => {
    const ev = new Ev(kind, { bubbles: true, cancelable: true, timeStamp: state.t,
                              touches: kind === 'touchend' ? [] : [{ clientX: state.x, clientY: state.y, identifier: id }] });
    target.dispatchEvent(ev);
    return ev;
  };
  const panAllowed = () => {
    for (let n = target; n && n instanceof Element; n = n.parentElement) {
      if (panNone.some(sel => n.matches(sel))) return false;
      if (n._scrollMax !== undefined) return true;
    }
    return true;
  };
  const scroller = () => { for (let n = target; n instanceof Element; n = n.parentElement) if (n._scrollMax !== undefined) return n; return null; };
  pointer('pointerdown', target);
  if (type === 'touch') touch('touchstart');
  return {
    get panning() { return state.panning; },
    move(nx, ny, dt = 16) {
      const dy = ny - state.y;
      state.x = nx; state.y = ny; state.t += dt;
      state.far = Math.max(state.far, Math.abs(nx - state.x0), Math.abs(ny - state.y0));
      if (state.panning) {
        const s = scroller();
        if (s) s.scrollTop = Math.max(0, Math.min(s._scrollMax, s.scrollTop - dy));
        if (type === 'touch') touch('touchmove');
        return;
      }
      pointer('pointermove');
      if (type !== 'touch') return;
      const tm = touch('touchmove');
      const far = Math.max(Math.abs(nx - state.x0), Math.abs(ny - state.y0)) >= slop;
      if (!tm.defaultPrevented && far && panAllowed()) {
        state.panning = true;
        pointer('pointercancel');
        const s = scroller();
        if (s) s.scrollTop = Math.max(0, Math.min(s._scrollMax, s.scrollTop - (ny - state.y0)));
      }
    },
    // A tap's click, as Chrome makes it: a finger's where it stayed under the slop, unless its touchend was
    // refused, on what it landed on; a pen's or a mouse's whatever it moved, on the box that held it (the
    // common ancestor of where it went down and where it came up)
    up(dt = 16) {
      state.t += dt;
      const holder = state.capture || target;
      if (!state.panning) pointer('pointerup');
      const te = type === 'touch' ? touch('touchend') : null;
      doc._fingers.delete(id);
      state.ended = true;
      if (state.panning || (te && (te.defaultPrevented || state.far >= slop))) return;
      (te ? target : holder).dispatchEvent(new Ev('click', { bubbles: true, cancelable: true, detail: 1 }));
    },
    cancel() { state.t += 16; pointer('pointercancel'); doc._fingers.delete(id); },
  };
}

module.exports = { Window, Ev, finger, parse };
