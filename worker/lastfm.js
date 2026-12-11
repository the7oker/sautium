/**
 * sautium-lastfm — the network's one road to Last.fm (LASTFM-WORKER-1).
 *
 * Last.fm's API key and secret are this Worker's secrets alone
 * (LASTFM_API_KEY, LASTFM_API_SECRET, set with `wrangler secret put` by the
 * owner): no release ships them. A node asks with its born key — every
 * request signed by it and bound to its time, its birth certificate checked
 * here by worker/birth.js, the notary's own code — and the Worker asks
 * Last.fm, on these routes alone:
 *   - an artist's info, top tags and similar artists, by name or MBID, and a
 *     tag's info: one item a request, the answer reshaped to the fields the
 *     app uses — every image dropped, Last.fm's `url` fields and the bios'
 *     licence notices kept — and kept in one countable cache: at most 40 MB,
 *     an answer kept whole days from the start of its fetch day, at most 30
 *     and never longer than an upstream Cache-Control or Expires allows
 *     (under a day, not at all), gone 14 days after the day it was last
 *     asked, filled only by a node's request;
 *   - the person's own account, through the ticket their node was handed at
 *     the session exchange: the scrobble (batches of at most 50), the
 *     now-playing, the newest listens of their history. The Worker signs
 *     only Last.fm's scrobbling methods, never a read, and only with the
 *     session key the asking node sends; it keeps none of it.
 * One Durable Object (LastfmDesk) holds the network's exact counter — at
 * most 49 000 calls in any 32 days, every call, retry and error counted, in
 * lanes for lookups, history, scrobbles, the session exchange and
 * now-playing — each key's share,
 * the one pace of 0.6 s, the stops (Last.fm's error 26 or 10 stops
 * everything, 33 everything but the scrobbling methods, its 29 backs the
 * pace off), and the cache. It keeps no record of who asked for what: one
 * count per key and lane over the key's own 32 days (never a day of it), the
 * network's count per lane and day, the cache's answers (lookups only,
 * nobody's in particular, each under exactly what Last.fm was asked, with the
 * day each was last asked), and the signatures of the last three minutes.
 * Workers Logs are off for this Worker (lastfm.toml), and nothing here logs a
 * request's contents. What an answer tells a node of the others is in its
 * share — the level their counts leave it and, once it has spent its share,
 * the first day one of their 32 days ends that would carry it further
 * (`moves_at`, a UTC midnight) — and in a kept answer: that the item was asked
 * before, and on which day (`fetched_at`, a UTC midnight); never whose.
 *
 * The owner's variables (Cloudflare's dashboard; keep_vars keeps them over a
 * deploy): PAUSED ("true": every route refuses), LASTFM_RESUMED_AT (an ISO
 * time: the stops Last.fm caused before it are lifted), DENIED_KEYS (node
 * public keys refused, whitespace-separated), HISTORY_BOUND (the newest
 * listens a history import reads, 5 000 when unset).
 */

import { bytesToHex, verifyBirthCertificate, verifySignatureBytes } from "./birth.js";

const UPSTREAM = "https://ws.audioscrobbler.com/2.0/";
const AUTH_PAGE = "https://www.last.fm/api/auth/";
// The client named, as Last.fm's terms ask; no address of a node's goes upstream.
const USER_AGENT = "Sautium-LastfmProxy/1 (+https://sautium.net)";

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

// The network's cap: every lane's calls in any 32 days. A constant, never a
// variable: Last.fm's terms (4.4) allow 50 000 a calendar month, and 49 000
// in any 32 days keeps every calendar month under it whatever clock Last.fm's
// month follows. Counted in days, the day under way and the 32 before it: a
// call counts for 32 days at least and 33 at most, so no stretch of 32 days
// escapes it — and no hour is kept, which for the few nodes of a lane would
// be their listening hours.
const NETWORK_CAP = 49_000;
// The network's window, in days; and a key's spend in a lane is one count
// over its own 32 days, from its first call in them — the legal read's "per
// key for the month" (§ 7), never which day it asked; its next call after
// them starts a new count.
const WINDOW_DAYS = 32;
// Starts at least this far apart, every lane's: over 0.5 s keeps any 300 s
// window within the terms' two a second on average.
const PACE_MS = 600;
// Last.fm's rate limit (error 29) pushes the pace's next start out, doubling
// from the first wait to the last while it lasts; an answer resets it.
const BACKOFF_FIRST_MS = 30_000;
const BACKOFF_LAST_MS = 15 * MINUTE;
const UPSTREAM_TIMEOUT_MS = 20_000;
// A request is good this long either side of the Worker's clock; its
// signature is remembered a whole window past the last instant the front
// takes it — a copy sent at that edge still meets it at the desk, its way
// there and the two clocks' difference included — so it is answered once.
const SKEW_S = 60;
const MAX_BODY_BYTES = 64 * 1024;
// The cache: what it keeps, in UTF-8 bytes of key and answer (the terms
// allow 50 MB, 4.3.4), how long a fetch lives, how long one unasked stays.
const CACHE_CAP_BYTES = 40_000_000;
const CACHE_LIFE_MS = 30 * DAY;
const CACHE_IDLE_MS = 14 * DAY;
const SWEEP_MS = 6 * HOUR;
// Keys born this recently share at most half of the lookup lane between
// them: a wave of fresh keys cannot take the network's month.
const YOUNG_MS = 7 * DAY;
const SCROBBLE_BATCH = 50;
const HISTORY_PAGE = 200;
const HISTORY_BOUND = 5_000;
const TAGS_KEPT = 30;
const SIMILAR_KEPT = 20;

// Each lane's cap in any 32 days (together NETWORK_CAP), a key's share's
// floor and ceiling (the history's follow the bound: one full read, a second
// after a removal, a month of syncs), and how long a request may wait for
// its turn in the pace before it is told when to come back.
const LANES = {
  lookup: { cap: 33_000, min: 100, max: 5_000, waitMs: 10_000 },
  history: { cap: 5_000, waitMs: 10_000 },
  scrobble: { cap: 5_500, min: 60, max: 600, waitMs: 20_000 },
  // The session exchange, apart from the scrobbles: a key whose scrobble
  // share is spent still connects — the connection that sends what waits.
  connect: { cap: 500, min: 10, max: 20, waitMs: 20_000 },
  nowplaying: { cap: 5_000, min: 0, max: 1_500, waitMs: 2_000 },
};
// Error 33 (Pro is gone) stops these; the scrobbling methods go on.
const READ_LANES = new Set(["lookup", "history"]);

// The six methods Last.fm exempts for scrobbling (LASTFM-PROXY-LEGAL-1 § 5.2):
// the only ones a server may sign. This Worker signs three of them.
const EXEMPT_METHODS = new Set([
  "track.scrobble", "track.updateNowPlaying", "track.removeNowPlaying",
  "auth.getSession", "auth.getToken", "auth.getMobileSession",
]);
const SIGNED_METHODS = new Set(["auth.getSession", "track.scrobble", "track.updateNowPlaying"]);

const TICKET_VERSION = "1";
const TICKET_LABEL = "sautium-lastfm-ticket-v1";

const MBID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

// ---------------------------------------------------------------------------
// The routes: what a node may ask, read and checked here, never passed on raw
// ---------------------------------------------------------------------------

const ROUTES = {
  "/v1/artist/info": { read: (req) => artistAsk(req, "artist.getInfo", "artistInfo", {}) },
  "/v1/artist/tags": { read: (req) => artistAsk(req, "artist.getTopTags", "artistTags", {}) },
  "/v1/artist/similar": {
    read: (req) => artistAsk(req, "artist.getSimilar", "artistSimilar", { limit: String(SIMILAR_KEPT) }),
  },
  "/v1/tag/info": { read: tagAsk },
  "/v1/history": { read: historyAsk },
  "/v1/auth/url": { read: authUrl },
  "/v1/auth/session": { read: sessionAsk },
  "/v1/scrobble": { read: scrobbleAsk },
  "/v1/nowplaying": { read: nowPlayingAsk },
};

function artistAsk(req, method, shape, extra) {
  // By name or by MBID, one of the two.
  if (!onlyKeys(req, ["artist", "mbid"]) || ("artist" in req) === ("mbid" in req)) return invalid();
  if ("mbid" in req) {
    if (typeof req.mbid !== "string" || !MBID_RE.test(req.mbid)) return invalid();
    return { lane: "lookup", method, shape, params: { mbid: req.mbid, ...extra },
             cacheKey: `${method}|mbid:${req.mbid}` };
  }
  const name = askedName(req.artist, 512);
  if (name === null) return invalid();
  return { lane: "lookup", method, shape, params: { artist: name, ...extra }, cacheKey: `${method}|name:${name}` };
}

function tagAsk(req) {
  const tag = onlyKeys(req, ["tag"]) ? askedName(req.tag, 256) : null;
  if (tag === null) return invalid();
  return { lane: "lookup", method: "tag.getInfo", shape: "tagInfo", params: { tag }, cacheKey: `tag.getInfo|name:${tag}` };
}

async function historyAsk(req, pubkey, env) {
  // The newest listens of the person's own account, the one their ticket
  // names, page by page down from `to`; never cached, never signed (a read).
  if (!onlyKeys(req, ["session", "to", "from"])) return invalid();
  const session = await readSession(req.session, pubkey, env);
  if (session.error) return session;
  const params = { user: session.username, limit: String(HISTORY_PAGE), extended: "0" };
  for (const bound of ["to", "from"]) {
    if (bound in req) {
      if (!Number.isInteger(req[bound]) || req[bound] < 0 || req[bound] > 4_102_444_800) return invalid();
      params[bound] = String(req[bound]);
    }
  }
  return { lane: "history", method: "user.getRecentTracks", shape: "history", params,
           cacheKey: null, bound: historyBound(env) };
}

function authUrl(req, pubkey, env) {
  // Last.fm's authorisation page with this Worker's key and the node's own
  // callback: nothing asked of Last.fm, nothing counted.
  const cb = onlyKeys(req, ["cb"]) ? text(req.cb, 512) : null;
  if (cb === null || !isHttpUrl(cb)) return invalid();
  return { answer: { ok: true, url: `${AUTH_PAGE}?${new URLSearchParams({ api_key: env.LASTFM_API_KEY, cb })}` } };
}

function sessionAsk(req) {
  // The token Last.fm sent the person's browser back with, exchanged for the
  // session; the answer carries the ticket that binds it to the asking key.
  const token = onlyKeys(req, ["token"]) ? text(req.token, 128) : null;
  if (token === null) return invalid();
  return { lane: "connect", method: "auth.getSession", shape: "session", params: { token }, cacheKey: null };
}

async function scrobbleAsk(req, pubkey, env) {
  if (!onlyKeys(req, ["session", "scrobbles"]) || !Array.isArray(req.scrobbles)
      || req.scrobbles.length < 1 || req.scrobbles.length > SCROBBLE_BATCH) return invalid();
  const session = await readSession(req.session, pubkey, env);
  if (session.error) return session;
  const params = { sk: session.sk };
  for (const [i, s] of req.scrobbles.entries()) {
    const play = readPlay(s, true);
    if (play === null) return invalid();
    for (const [k, v] of Object.entries(play)) params[`${k}[${i}]`] = v;
  }
  return { lane: "scrobble", method: "track.scrobble", shape: "scrobbled", params, cacheKey: null };
}

async function nowPlayingAsk(req, pubkey, env) {
  const { session: given, ...rest } = req;
  const session = await readSession(given, pubkey, env);
  if (session.error) return session;
  const play = readPlay(rest, false);
  if (play === null) return invalid();
  return { lane: "nowplaying", method: "track.updateNowPlaying", shape: "nowPlaying",
           params: { sk: session.sk, ...play }, cacheKey: null };
}

function readPlay(s, timed) {
  // One play as Last.fm's scrobbling methods take it.
  const keys = timed ? ["artist", "track", "timestamp", "album", "duration"] : ["artist", "track", "album", "duration"];
  if (!isPlainObject(s) || !onlyKeys(s, keys)) return null;
  const artist = text(s.artist, 512);
  const track = text(s.track, 512);
  if (artist === null || track === null) return null;
  const play = { artist, track };
  if (timed) {
    if (!Number.isInteger(s.timestamp) || s.timestamp < 1_000_000_000 || s.timestamp > 4_102_444_800) return null;
    play.timestamp = String(s.timestamp);
  }
  if (s.album !== undefined && s.album !== null) {
    const album = text(s.album, 512);
    if (album === null) return null;
    play.album = album;
  }
  if (s.duration !== undefined && s.duration !== null) {
    if (!Number.isInteger(s.duration) || s.duration < 1 || s.duration > 86_400) return null;
    play.duration = String(s.duration);
  }
  return play;
}

function historyBound(env) {
  const n = Number(env.HISTORY_BOUND);
  return Number.isInteger(n) && n >= HISTORY_PAGE && n <= 100_000 ? n : HISTORY_BOUND;
}

// ---------------------------------------------------------------------------
// The ticket: the session a node earned through this Worker, bound to its key
// ---------------------------------------------------------------------------
// HMAC-SHA-256 over (version, node key, username, session key) under a key
// derived from the API secret with a fixed label, never the secret itself.
// Stateless: the Worker stores no session, and a session another key holds
// (a copied backup on a node of its own, a stolen key) signs nothing here. A
// new API secret, or a node's new key, means connecting Last.fm again.

async function ticketKey(env) {
  const secret = await crypto.subtle.importKey("raw", utf8(env.LASTFM_API_SECRET), { name: "HMAC", hash: "SHA-256" },
                                               false, ["sign"]);
  const derived = await crypto.subtle.sign("HMAC", secret, utf8(TICKET_LABEL));
  return crypto.subtle.importKey("raw", derived, { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"]);
}

function ticketMessage(pubkey, username, sk) {
  return utf8(`${TICKET_VERSION}\n${pubkey}\n${username}\n${sk}`);
}

async function mintTicket(env, pubkey, username, sk) {
  const mac = await crypto.subtle.sign("HMAC", await ticketKey(env), ticketMessage(pubkey, username, sk));
  return `${TICKET_VERSION}.${base64Url(new Uint8Array(mac))}`;
}

async function readSession(session, pubkey, env) {
  if (!isPlainObject(session) || !onlyKeys(session, ["username", "sk", "ticket"])) return invalid();
  const username = text(session.username, 64);
  const sk = text(session.sk, 128);
  if (username === null || sk === null || typeof session.ticket !== "string") return invalid();
  const [version, mac, ...more] = session.ticket.split(".");
  const macBytes = version === TICKET_VERSION && more.length === 0 ? fromBase64Url(mac) : null;
  if (macBytes === null || macBytes.length !== 32
      || !(await crypto.subtle.verify("HMAC", await ticketKey(env), macBytes, ticketMessage(pubkey, username, sk)))) {
    return { status: 403, error: "ticket" };
  }
  return { username, sk };
}

// ---------------------------------------------------------------------------
// The front: who may ask
// ---------------------------------------------------------------------------

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return request.method === "GET" ? json({ ok: true }) : json({ error: "method" }, 405);
    }
    const route = Object.hasOwn(ROUTES, url.pathname) ? ROUTES[url.pathname] : null;
    if (route === null) return json({ error: "not_found" }, 404);
    if (request.method !== "POST") return json({ error: "method" }, 405);
    if (!(await env.BRAKE_ADDRESS.limit({ key: addressKey(request.headers.get("CF-Connecting-IP") || "") })).success) {
      return busy(60);
    }
    if (paused(env)) return json({ error: "stopped" }, 503);
    const read = await readEnvelope(request);
    if (read.error) return json({ error: read.error }, read.status);
    const who = await admit(read.envelope, url.pathname, env);
    if (who.error) return json({ error: who.error }, who.status);
    const ask = await route.read(who.req, who.pubkey, env);
    if (ask.error) return json({ error: ask.error }, ask.status);
    if (ask.answer) return json(ask.answer);
    const desk = env.DESK.get(env.DESK.idFromName("desk"));
    return desk.fetch("https://desk/ask", {
      method: "POST",
      body: JSON.stringify({ ...ask, pubkey: who.pubkey, born: who.born, sig: who.sig, until: who.until }),
    });
  },
};

async function readEnvelope(request) {
  // {cert, ts, nonce, req, sig}: `req` is the request's JSON text, so the
  // signature covers its bytes as sent; the nonce makes two asks of the same
  // thing in one second two requests, not one request and its replay.
  const type = (request.headers.get("Content-Type") || "").split(";")[0].trim().toLowerCase();
  if (type !== "application/json") return { status: 415, error: "type" };
  if (!request.body) return { status: 400, error: "invalid" };
  if (Number(request.headers.get("Content-Length")) > MAX_BODY_BYTES) return { status: 413, error: "too_large" };
  const reader = request.body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_BODY_BYTES) {
      await reader.cancel();
      return { status: 413, error: "too_large" };
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(size);
  let at = 0;
  for (const c of chunks) { bytes.set(c, at); at += c.byteLength; }
  let envelope;
  try {
    envelope = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  } catch {
    return { status: 400, error: "invalid" };
  }
  if (!isPlainObject(envelope) || !onlyKeys(envelope, ["cert", "ts", "nonce", "req", "sig"])
      || !Number.isInteger(envelope.ts) || typeof envelope.nonce !== "string" || !/^[0-9a-f]{32}$/.test(envelope.nonce)
      || typeof envelope.req !== "string" || typeof envelope.sig !== "string") {
    return { status: 400, error: "invalid" };
  }
  return { envelope };
}

async function admit(envelope, path, env) {
  // The time first (nothing to verify for a stale request), then the
  // certificate, the denylist, and the request's own signature.
  // A node whose clock is off signs again by this one's, which every answer
  // says (json).
  if (Math.abs(Math.floor(Date.now() / 1000) - envelope.ts) > SKEW_S) return { status: 401, error: "stale" };
  const cert = envelope.cert;
  if (!(await verifyBirthCertificate(cert))) return { status: 401, error: "unborn" };
  if (deniedKeys(env).has(cert.pubkey)) return { status: 403, error: "denied" };
  const message = utf8(`sautium-lastfm:v1:${path}:${envelope.ts}:${envelope.nonce}:${await sha256Hex(envelope.req)}`);
  if (!(await verifySignatureBytes(message, envelope.sig, cert.pubkey))) return { status: 401, error: "signature" };
  let req;
  try {
    req = JSON.parse(envelope.req);
  } catch {
    return invalid();
  }
  if (!isPlainObject(req)) return invalid();
  return { req, pubkey: cert.pubkey, born: Date.parse(cert.issued_at), sig: envelope.sig.toLowerCase(),
           until: (envelope.ts + 2 * SKEW_S + 1) * 1000 };
}

function deniedKeys(env) {
  return new Set(String(env.DENIED_KEYS || "").toLowerCase().split(/\s+/).filter(Boolean));
}

function paused(env) {
  // The owner's brake, or a deploy without its key: nothing is asked of
  // Last.fm, and no stop is recorded for a key that was never there.
  return ["true", "1", "yes"].includes(String(env.PAUSED || "").trim().toLowerCase())
    || !env.LASTFM_API_KEY || !env.LASTFM_API_SECRET;
}

function addressKey(ip) {
  // The brake's bucket: the exact IPv4 address, an IPv6 address's /48 (one
  // customer's allocation). Held by the binding for its minute, never here.
  if (!ip.includes(":")) return ip;
  const [head, tail = ""] = ip.split("::");
  const left = head ? head.split(":") : [];
  const right = tail ? tail.split(":") : [];
  const groups = ip.includes("::") ? [...left, ...Array(8 - left.length - right.length).fill("0"), ...right] : left;
  return groups.slice(0, 3).map((g) => g.toLowerCase().replace(/^0+(?=.)/, "")).join(":") + "::/48";
}

// ---------------------------------------------------------------------------
// The desk: the counter, the shares, the pace, the stops and the cache
// ---------------------------------------------------------------------------

export class LastfmDesk {
  constructor(state, env) {
    this.state = state;
    this.env = env;
    this.sql = state.storage.sql;
    // The pace's next start, and the backoff Last.fm's rate limit set: kept
    // in storage too while one is armed, so a restart does not forget it.
    this.next = 0;
    this.backoffMs = 0;
    this.backoffUntil = 0;
    this.lastStart = 0;
    // The window's counts, the network's and each lane's, in memory: read
    // from storage once a day (the window moves by days), kept with every
    // turn given or given back in between — no request sums the store.
    this.totals = null;
    // Each lane's water level (levelOf), until a call in the lane is counted
    // or given back, or time moves it.
    this.levels = new Map();
    // Lookups on their way upstream, by cache key: a second asker of the
    // same item waits for the first one's answer instead of a call of its own.
    this.inflight = new Map();
    state.blockConcurrencyWhile(async () => {
      for (const ddl of [
        `CREATE TABLE IF NOT EXISTS lane_calls (lane TEXT NOT NULL, day INTEGER NOT NULL, n INTEGER NOT NULL,
                                                PRIMARY KEY (lane, day)) WITHOUT ROWID`,
        `CREATE TABLE IF NOT EXISTS node_spend (lane TEXT NOT NULL, pubkey TEXT NOT NULL, started INTEGER NOT NULL,
                                                n INTEGER NOT NULL, PRIMARY KEY (lane, pubkey)) WITHOUT ROWID`,
        `CREATE TABLE IF NOT EXISTS nodes (pubkey TEXT PRIMARY KEY, born INTEGER NOT NULL) WITHOUT ROWID`,
        `CREATE TABLE IF NOT EXISTS stops (kind TEXT PRIMARY KEY, at INTEGER NOT NULL, code INTEGER NOT NULL)
           WITHOUT ROWID`,
        `CREATE TABLE IF NOT EXISTS seen (sig TEXT PRIMARY KEY, until INTEGER NOT NULL) WITHOUT ROWID`,
        "CREATE INDEX IF NOT EXISTS seen_until ON seen (until)",
        `CREATE TABLE IF NOT EXISTS cache (k TEXT PRIMARY KEY, body TEXT NOT NULL, bytes INTEGER NOT NULL,
                                           used INTEGER NOT NULL, expires INTEGER NOT NULL)`,
        "CREATE INDEX IF NOT EXISTS cache_used ON cache (used)",
        `CREATE TABLE IF NOT EXISTS backoff (id INTEGER PRIMARY KEY CHECK (id = 1), until INTEGER NOT NULL,
                                             ms INTEGER NOT NULL)`,
      ]) this.sql.exec(ddl);
      const armed = this.sql.exec("SELECT until, ms FROM backoff").toArray()[0];
      if (armed) [this.next, this.backoffMs, this.backoffUntil] = [armed.until, armed.ms, armed.until];
      if ((await state.storage.getAlarm()) === null) await state.storage.setAlarm(Date.now() + SWEEP_MS);
    });
  }

  async fetch(request) {
    const [status, body] = await this.ask(await request.json());
    return json(body, status);
  }

  async alarm() {
    this.sweep(Date.now());
    await this.state.storage.setAlarm(Date.now() + SWEEP_MS);
  }

  async ask(ask) {
    const now = Date.now();
    this.sql.exec("DELETE FROM seen WHERE until < ?", now);
    if (!this.sql.exec("INSERT INTO seen (sig, until) VALUES (?, ?) ON CONFLICT (sig) DO NOTHING RETURNING sig",
                       ask.sig, ask.until).toArray().length) {
      return [409, { error: "replayed" }];
    }
    const stop = this.stopFor(ask.lane);
    if (stop) return [503, { error: "stopped", since: new Date(stop.at).toISOString() }];
    const extra = ask.lane === "history" ? { bound: ask.bound } : {};
    if (ask.cacheKey !== null) {
      const kept = this.cached(ask.cacheKey, now);
      if (kept) return [200, { ...kept, ...extra, cached: true, charged: false, share: this.shareOf(ask, now) }];
      const pending = this.inflight.get(ask.cacheKey);
      if (pending) {
        const [status, body] = await pending;
        return [status, { ...body, ...extra, charged: false, share: this.shareOf(ask, Date.now()) }];
      }
    }
    const refusal = this.reserve(ask, now);
    if (refusal) return refusal;
    const call = this.call(ask);
    if (ask.cacheKey !== null) this.inflight.set(ask.cacheKey, call);
    try {
      const [status, body, charged = true] = await call;
      return [status, { ...body, ...extra, charged, share: this.shareOf(ask, Date.now()) }];
    } finally {
      if (ask.cacheKey !== null) this.inflight.delete(ask.cacheKey);
    }
  }

  laneOf(name) {
    if (name !== "history") return LANES[name];
    const pages = Math.ceil(historyBound(this.env) / (HISTORY_PAGE - 1));
    return { ...LANES.history, min: pages + 10, max: 2 * pages + 30 };
  }

  reserve(ask, now) {
    // The network's cap, the lane's, the key's share (and the young keys'
    // half of the lookups), then a turn in the pace — counted when given,
    // before the call: what Last.fm receives, answered or not, is a call.
    const lane = this.laneOf(ask.lane);
    const day = Math.floor(now / DAY);
    const totals = this.totalsAt(day);
    const inLane = totals.lanes.get(ask.lane) ?? 0;
    if (totals.network >= NETWORK_CAP || inLane >= lane.cap) {
      // Free again when the window's oldest day of what is full leaves it.
      const oldest = totals.network >= NETWORK_CAP ? Math.min(...totals.oldest.values()) : totals.oldest.get(ask.lane);
      return [503, { error: "spent", lane: ask.lane,
                     frees_at: new Date((oldest + WINDOW_DAYS + 1) * DAY).toISOString() }];
    }
    const share = this.shareOf(ask, now);
    const young = ask.lane === "lookup" && now - ask.born < YOUNG_MS
      && this.levelOf("lookup", now).young >= Math.floor(lane.cap / 2);
    if (share.spent >= share.share || young) {
      // The later of what holds the key: its share — until the first instant
      // the level would carry it past its spent, or its own 32 days ending —
      // and, for a young key, the young keys' half — its first week's end.
      const frees = Math.max(young ? ask.born + YOUNG_MS : 0,
                             share.spent >= share.share ? Date.parse(share.moves_at ?? share.renews_at) : 0);
      return [403, { error: "share_spent", share, young, frees_at: new Date(frees).toISOString() }];
    }
    const slot = Math.max(now, this.next);
    if (slot - now > lane.waitMs) return busy429(slot - now);
    this.next = slot + PACE_MS;
    const since = day - WINDOW_DAYS;
    const started = this.state.storage.transactionSync(() => {
      this.sql.exec(`INSERT INTO lane_calls (lane, day, n) VALUES (?, ?, 1)
                     ON CONFLICT (lane, day) DO UPDATE SET n = n + 1`, ask.lane, day);
      this.sql.exec(`INSERT INTO nodes (pubkey, born) VALUES (?, ?)
                     ON CONFLICT (pubkey) DO UPDATE SET born = excluded.born`, ask.pubkey, ask.born);
      // The key's count, or a new one once its 32 days have ended
      return this.sql.exec(`INSERT INTO node_spend (lane, pubkey, started, n) VALUES (?, ?, ?, 1)
                            ON CONFLICT (lane, pubkey) DO UPDATE SET
                              n = CASE WHEN started > ? THEN n + 1 ELSE 1 END,
                              started = CASE WHEN started > ? THEN started ELSE excluded.started END
                            RETURNING started`, ask.lane, ask.pubkey, day, since, since).one().started;
    });
    totals.network += 1;
    totals.lanes.set(ask.lane, inLane + 1);
    if (!totals.oldest.has(ask.lane)) totals.oldest.set(ask.lane, day);
    this.levels.delete(ask.lane);
    Object.assign(ask, { slot, day, started });
    return null;
  }

  release(ask) {
    // A turn given and not taken — a stop, or the backoff a 29 began, came
    // while it waited: Last.fm was asked nothing, and nothing is counted.
    this.state.storage.transactionSync(() => {
      this.sql.exec("UPDATE lane_calls SET n = n - 1 WHERE lane = ? AND day = ?", ask.lane, ask.day);
      this.sql.exec("UPDATE node_spend SET n = n - 1 WHERE lane = ? AND pubkey = ? AND started = ?",
                    ask.lane, ask.pubkey, ask.started);
      // A count the turn began is no count: the key has none, as before it.
      this.sql.exec("DELETE FROM node_spend WHERE lane = ? AND pubkey = ? AND n = 0", ask.lane, ask.pubkey);
    });
    if (this.totals !== null) {
      this.totals.network -= 1;
      this.totals.lanes.set(ask.lane, this.totals.lanes.get(ask.lane) - 1);
    }
    this.levels.delete(ask.lane);
  }

  totalsAt(day) {
    // The window's counts, the network's and each lane's, and each lane's
    // oldest counted day, as of this day: read from storage when the day
    // turns (and a new instance's first ask), kept with every turn given or
    // given back in between.
    if (this.totals !== null && this.totals.day === day) return this.totals;
    const lanes = new Map();
    const oldest = new Map();
    let network = 0;
    for (const r of this.sql.exec(`SELECT lane, sum(n) AS n, min(day) AS first FROM lane_calls
                                    WHERE day >= ? AND n > 0 GROUP BY lane`, day - WINDOW_DAYS).toArray()) {
      lanes.set(r.lane, r.n);
      oldest.set(r.lane, r.first);
      network += r.n;
    }
    this.totals = { day, network, lanes, oldest };
    return this.totals;
  }

  ownOf(lane, pubkey, now) {
    // The key's count in the lane while its 32 days run; null once they ended.
    const row = this.sql.exec("SELECT started, n FROM node_spend WHERE lane = ? AND pubkey = ?", lane, pubkey)
      .toArray()[0];
    return row !== undefined && row.started > Math.floor(now / DAY) - WINDOW_DAYS ? row : null;
  }

  levelOf(laneName, now) {
    // The lane's water level over the keys counting in it — a key among them,
    // or one more key that has spent nothing — and, for the lookups, what
    // the keys born this week have spent between them. Kept until a call in
    // the lane is counted or given back, or until the first instant time
    // moves it: a key's 32 days ending (it counts no more), a key turning 7
    // days old (its spend leaves the young keys' half). Both instants are
    // read in the pass that sums the spends, so keeping costs no read, and a
    // refusal is never answered from a level time has moved.
    const kept = this.levels.get(laneName);
    if (kept !== undefined && now < kept.until) return kept;
    const cap = this.laneOf(laneName).cap;
    const since = Math.floor(now / DAY) - WINDOW_DAYS;
    const rows = this.sql.exec("SELECT started, n FROM node_spend WHERE lane = ? AND started > ?", laneName, since)
      .toArray();
    const spends = rows.map((r) => r.n);
    // The level at each of the next instants a key's 32 days end — at most
    // 32 of them, one a day — while no call is counted: a call counted only
    // lowers it, so none comes sooner. A key at its share hears the first
    // that would carry it (shareOf's moves_at).
    const ends = [...new Set(rows.map((r) => (r.started + WINDOW_DAYS) * DAY))].sort((a, b) => a - b);
    const largest = [...rows].sort((a, b) => b.n - a.n);
    const schedule = ends.map((end) => [end, sortedLevel(cap, largest.filter((r) => (r.started + WINDOW_DAYS) * DAY > end)
                                                               .map((r) => r.n))]);
    let until = ends.length ? ends[0] : Infinity;
    let young = 0;
    if (laneName === "lookup") {
      const kids = this.sql.exec(`SELECT coalesce(sum(s.n), 0) AS n, min(k.born) AS first
                                    FROM node_spend s JOIN nodes k ON k.pubkey = s.pubkey
                                   WHERE s.lane = 'lookup' AND s.started > ? AND k.born > ?`,
                                 since, now - YOUNG_MS).one();
      young = kids.n;
      if (kids.first !== null) until = Math.min(until, kids.first + YOUNG_MS);
    }
    const level = { counting: waterLevel(cap, spends), newcomer: waterLevel(cap, [...spends, 0]), young, schedule,
                    until };
    this.levels.set(laneName, level);
    return level;
  }

  shareOf(ask, now) {
    // The key's share: the water level that, every live key taking up to
    // it, fills the lane — what the keys over it have spent comes off the
    // lane, the rest is split between the others — within the lane's floor
    // and ceiling. A key that spends rises to it alone; a quiet one's room
    // stays the others' only while it is quiet. The word holds for the key
    // until its 32 days end (`renews_at`): its count starts over then, and
    // only an ask learns the new word — a node that keeps it asks again from
    // that time, never before. A key at its share hears, too, the first
    // instant before then that the others' 32 days ending would raise its
    // share past what it spent (`moves_at`), and only one that would: a key
    // the floor or the ceiling holds hears none. A key with no count hears
    // again the next day: the level moves with the others' spends.
    const lane = this.laneOf(ask.lane);
    const own = this.ownOf(ask.lane, ask.pubkey, now);
    const level = this.levelOf(ask.lane, now);
    const bounded = (l) => Math.min(lane.max, Math.max(lane.min, Math.floor(l)));
    const share = bounded(own !== null ? level.counting : level.newcomer);
    const renews = own !== null ? (own.started + WINDOW_DAYS) * DAY : (Math.floor(now / DAY) + 1) * DAY;
    const moves = own !== null && own.n >= share
      ? level.schedule.find(([end, l]) => end < renews && bounded(l) > own.n)?.[0] ?? null
      : null;
    return { lane: ask.lane, spent: own !== null ? own.n : 0, share, renews_at: new Date(renews).toISOString(),
             moves_at: moves === null ? null : new Date(moves).toISOString() };
  }

  async call(ask) {
    // Its turn, and never closer to the last start than the pace, whatever a
    // timer's lateness did to the turns given before. The answer, and
    // whether Last.fm was asked: a turn given back unasked is no charge.
    for (let wait = ask.slot - Date.now(); wait > 0; wait = ask.slot - Date.now()) await sleep(wait);
    for (let wait = this.lastStart + PACE_MS - Date.now(); wait > 0; wait = this.lastStart + PACE_MS - Date.now()) {
      await sleep(wait);
    }
    // What Last.fm said while the turn waited holds for it too: a stop, or
    // the backoff its 29 began, gives the turn back unasked.
    const stop = this.stopFor(ask.lane);
    if (stop) {
      this.release(ask);
      return [503, { error: "stopped", since: new Date(stop.at).toISOString() }, false];
    }
    if (this.backoffUntil > Date.now()) {
      this.release(ask);
      return [...busy429(this.backoffUntil - Date.now()), false];
    }
    const started = Date.now();
    this.lastStart = started;
    const answer = await upstream(ask, this.env);
    const now = Date.now();
    // A call that left before the backoff now armed — another call's 29
    // came while it was on its way — answers within that backoff's episode:
    // its 29 doubles nothing, its success ends nothing, and the turns
    // waiting go back unasked until the backoff is over.
    const fresh = started >= this.backoffUntil;
    if (answer.kind === "stop") {
      this.sql.exec(`INSERT INTO stops (kind, at, code) VALUES (?, ?, ?)
                     ON CONFLICT (kind) DO UPDATE SET at = excluded.at, code = excluded.code`,
                    answer.code === 33 ? "reads" : "all", now, answer.code);
      return [503, { error: "stopped", since: new Date(now).toISOString() }];
    }
    if (answer.kind === "refused") {
      if (fresh) this.backoffMs = Math.min(BACKOFF_LAST_MS, Math.max(BACKOFF_FIRST_MS, this.backoffMs * 2));
      this.backoffUntil = Math.max(this.backoffUntil, now + this.backoffMs);
      this.next = Math.max(this.next, this.backoffUntil);
      this.sql.exec(`INSERT INTO backoff (id, until, ms) VALUES (1, ?, ?)
                     ON CONFLICT (id) DO UPDATE SET until = excluded.until, ms = excluded.ms`,
                    this.backoffUntil, this.backoffMs);
      return busy429(this.next - now);
    }
    if (answer.kind === "transient") return [502, { error: "upstream" }];
    if (this.backoffMs && fresh) {
      this.backoffMs = 0;
      this.backoffUntil = 0;
      this.sql.exec("DELETE FROM backoff");
    }
    let body;
    if (answer.kind === "verdict") {
      body = { ok: false, lastfm: { error: answer.code, message: answer.message } };
      // Not found is Last.fm's word on the item, kept like an answer.
      if (answer.code !== 6 || ask.cacheKey === null) return [200, body];
    } else {
      const data = SHAPES[ask.shape](answer.doc);
      if (ask.shape === "session") {
        if (!data.username || !data.sk) return [502, { error: "upstream" }];
        data.ticket = await mintTicket(this.env, ask.pubkey, data.username, data.sk);
      }
      if (ask.cacheKey === null) return [200, { ok: true, data }];
      body = { ok: true, data };
    }
    const life = Math.min(CACHE_LIFE_MS, answer.lifeMs);
    // Kept whole days from the start of its fetch day, as many as its life
    // allows, none under a day, and said as those days: a hit costs nothing,
    // so a node could ask until the first miss, and an end or a stamp at any
    // instant but a midnight would date one person's page or play for it.
    const fetched = midnight(now);
    const end = fetched + Math.floor(life / DAY) * DAY;
    body = { ...body, fetched_at: new Date(fetched).toISOString(), expires_at: new Date(end).toISOString() };
    if (end > now) this.keep(ask.cacheKey, body, now, end);
    return [200, body];
  }

  cached(key, now) {
    const row = this.sql.exec("SELECT body, used, expires FROM cache WHERE k = ?", key).toArray()[0];
    if (!row) return null;
    if (row.expires <= now || row.used <= now - CACHE_IDLE_MS) {
      this.sql.exec("DELETE FROM cache WHERE k = ?", key);
      return null;
    }
    // The order the cap evicts in, and the 14 days unasked, read in days: a
    // hit writes the day it came, never its instant, at most once a day.
    if (row.used < midnight(now)) this.sql.exec("UPDATE cache SET used = ? WHERE k = ?", midnight(now), key);
    return JSON.parse(row.body);
  }

  keep(key, body, now, expires) {
    // Into the cache, under the day it was asked: the least recently asked
    // going first while it is full.
    const text = JSON.stringify(body);
    const bytes = utf8(key).byteLength + utf8(text).byteLength;
    if (bytes > CACHE_CAP_BYTES) return;
    this.state.storage.transactionSync(() => {
      this.sql.exec("DELETE FROM cache WHERE k = ?", key);
      let total = this.sql.exec("SELECT coalesce(sum(bytes), 0) AS n FROM cache").one().n;
      while (total + bytes > CACHE_CAP_BYTES) {
        total -= this.sql.exec(`DELETE FROM cache WHERE k = (SELECT k FROM cache ORDER BY used LIMIT 1)
                                RETURNING bytes`).one().bytes;
      }
      this.sql.exec("INSERT INTO cache (k, body, bytes, used, expires) VALUES (?, ?, ?, ?, ?)",
                    key, text, bytes, midnight(now), expires);
    });
  }

  stopFor(lane) {
    // A stop Last.fm caused holds until the owner's LASTFM_RESUMED_AT names a
    // time after it; a lifted one is gone, so removing the variable later
    // brings none back.
    const resumed = Date.parse(this.env.LASTFM_RESUMED_AT || "");
    if (!Number.isNaN(resumed)) this.sql.exec("DELETE FROM stops WHERE at < ?", resumed);
    return this.sql.exec("SELECT kind, at, code FROM stops").toArray()
      .find((s) => s.kind === "all" || (s.kind === "reads" && READ_LANES.has(lane))) ?? null;
  }

  sweep(now) {
    const day = Math.floor(now / DAY);
    this.sql.exec("DELETE FROM cache WHERE expires <= ? OR used <= ?", now, now - CACHE_IDLE_MS);
    this.sql.exec("DELETE FROM lane_calls WHERE day < ?", day - WINDOW_DAYS);
    this.sql.exec("DELETE FROM node_spend WHERE started <= ?", day - WINDOW_DAYS);
    this.sql.exec("DELETE FROM nodes WHERE pubkey NOT IN (SELECT pubkey FROM node_spend)");
    this.sql.exec("DELETE FROM seen WHERE until < ?", now);
  }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function midnight(ms) {
  // The UTC day an instant falls in, as its first millisecond
  return Math.floor(ms / DAY) * DAY;
}

function waterLevel(capacity, spends) {
  return sortedLevel(capacity, [...spends].sort((a, b) => b - a));
}

function sortedLevel(capacity, sorted) {
  // waterLevel over spends already sorted, the largest first
  let rest = capacity;
  for (let k = 0; k < sorted.length; k++) {
    const level = rest / (sorted.length - k);
    if (sorted[k] <= level) return level;
    rest -= sorted[k];
  }
  return 0;
}

// ---------------------------------------------------------------------------
// Last.fm
// ---------------------------------------------------------------------------

async function upstream(ask, env) {
  // One call: {kind: ok | verdict | stop | refused | transient}. Every
  // request is a POST, its contents in the body, as Last.fm's clients send
  // them; only the scrobbling methods are signed.
  const params = { ...ask.params, method: ask.method, api_key: env.LASTFM_API_KEY };
  if (SIGNED_METHODS.has(ask.method)) params.api_sig = await apiSignature(params, env.LASTFM_API_SECRET);
  params.format = "json";
  let response;
  let body;
  try {
    response = await fetch(UPSTREAM, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT,
                 Accept: "application/json" },
      body: new URLSearchParams(params).toString(),
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    });
    body = await response.text();
  } catch {
    return { kind: "transient" };
  }
  let doc = null;
  try {
    doc = JSON.parse(body);
  } catch {
    // not the API's answer
  }
  if (isPlainObject(doc) && doc.error !== undefined && doc.error !== null) {
    const code = Number(doc.error);
    if (code === 26 || code === 10 || code === 33) return { kind: "stop", code };
    if (code === 29) return { kind: "refused" };
    if (code === 8 || code === 11 || code === 16) return { kind: "transient" };
    return { kind: "verdict", code, message: typeof doc.message === "string" ? doc.message.slice(0, 300) : "",
             lifeMs: cacheLife(response.headers) };
  }
  if (response.status >= 500) return { kind: "transient" };
  // A page that is not the API's answer (a challenge, a block) is a refusal.
  if (!response.ok || !isPlainObject(doc)) return { kind: "refused" };
  return { kind: "ok", doc, lifeMs: cacheLife(response.headers) };
}

async function apiSignature(params, secret) {
  // Last.fm's api_sig: the parameters sorted by name, each name followed by
  // its value, then the secret, MD5'd — for the exempt methods alone.
  if (!EXEMPT_METHODS.has(params.method)) throw new Error("only Last.fm's scrobbling methods are signed");
  const names = Object.keys(params).filter((k) => k !== "format" && k !== "callback").sort();
  const digest = await crypto.subtle.digest("MD5", utf8(names.map((k) => k + params[k]).join("") + secret));
  return bytesToHex(new Uint8Array(digest));
}

function cacheLife(headers) {
  // How long an answer may be kept: 30 days, or less where Last.fm says less.
  let life = CACHE_LIFE_MS;
  const control = (headers.get("Cache-Control") || "").toLowerCase();
  if (/\b(no-store|no-cache|private)\b/.test(control)) return 0;
  const maxAge = control.match(/\bmax-age=(\d+)/);
  if (maxAge) life = Math.min(life, Number(maxAge[1]) * 1000);
  const expires = Date.parse(headers.get("Expires") || "");
  if (!Number.isNaN(expires)) life = Math.min(life, expires - Date.now());
  return Math.max(0, life);
}

// The answers as the app uses them: names, MBIDs, counts, texts, Last.fm's
// own urls — never an image.
const SHAPES = {
  artistInfo(doc) {
    const a = isPlainObject(doc.artist) ? doc.artist : {};
    const stats = isPlainObject(a.stats) ? a.stats : {};
    const bio = isPlainObject(a.bio) ? a.bio : {};
    return { name: str(a.name), mbid: str(a.mbid), url: str(a.url), listeners: int(stats.listeners),
             playcount: int(stats.playcount), bio: { summary: str(bio.summary), content: str(bio.content) } };
  },
  artistTags(doc) {
    return { tags: list(doc.toptags?.tag).slice(0, TAGS_KEPT)
      .map((t) => ({ name: str(t.name), count: int(t.count), url: str(t.url) })) };
  },
  artistSimilar(doc) {
    return { similar: list(doc.similarartists?.artist).slice(0, SIMILAR_KEPT)
      .map((a) => ({ name: str(a.name), mbid: str(a.mbid), match: num(a.match), url: str(a.url) })) };
  },
  tagInfo(doc) {
    const t = isPlainObject(doc.tag) ? doc.tag : {};
    const wiki = isPlainObject(t.wiki) ? t.wiki : {};
    return { name: str(t.name), url: str(t.url), wiki: { summary: str(wiki.summary), content: str(wiki.content) } };
  },
  history(doc) {
    // A page of listens, newest first; the one playing now carries no date
    // and is no listen.
    const page = isPlainObject(doc.recenttracks) ? doc.recenttracks : {};
    const attr = isPlainObject(page["@attr"]) ? page["@attr"] : {};
    return {
      total: int(attr.total),
      listens: list(page.track).filter((t) => isPlainObject(t.date) && t["@attr"]?.nowplaying !== "true")
        .map((t) => ({ played_at: int(t.date.uts), artist: str(t.artist?.["#text"]), artist_mbid: str(t.artist?.mbid),
                       title: str(t.name), mbid: str(t.mbid), album: str(t.album?.["#text"]),
                       album_mbid: str(t.album?.mbid) })),
    };
  },
  session(doc) {
    const s = isPlainObject(doc.session) ? doc.session : {};
    return { username: str(s.name), sk: str(s.key) };
  },
  scrobbled(doc) {
    const attr = isPlainObject(doc.scrobbles?.["@attr"]) ? doc.scrobbles["@attr"] : {};
    return { accepted: int(attr.accepted), ignored: int(attr.ignored),
             ignored_codes: list(doc.scrobbles?.scrobble).map((s) => int(s.ignoredMessage?.code)) };
  },
  nowPlaying() {
    return {};
  },
};

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

function json(body, status = 200) {
  // Every answer says this clock (`now`, in seconds): a node reads the
  // instants named here by it on its own clock, and signs by it.
  return new Response(JSON.stringify({ ...body, now: Date.now() / 1000 }), {
    status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
  });
}

function busy(retryAfterS) {
  return new Response(JSON.stringify({ error: "busy", retry_after: retryAfterS, now: Date.now() / 1000 }), {
    status: 429, headers: { "Content-Type": "application/json", "Retry-After": String(retryAfterS) },
  });
}

function busy429(waitMs) {
  return [429, { error: "busy", retry_after: Math.max(1, Math.ceil(waitMs / 1000)) }];
}

function invalid() {
  return { status: 400, error: "invalid" };
}

function isPlainObject(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

function onlyKeys(obj, allowed) {
  return isPlainObject(obj) && Object.keys(obj).every((k) => allowed.includes(k));
}

function text(v, max) {
  // A non-empty string of at most `max` characters, else null.
  return typeof v === "string" && v.trim() !== "" && [...v].length <= max ? v : null;
}

function isHttpUrl(v) {
  try {
    const u = new URL(v);
    return u.protocol === "http:" || u.protocol === "https:";
  } catch {
    return false;
  }
}

function askedName(v, max) {
  // An artist's or a tag's name as Last.fm is asked it — composed (NFC),
  // without the whitespace round it, its case its own — and as the cache
  // keys the answer: one string for both, so an answer is kept only under
  // what was asked, and no spelling a node chooses (a padding, decomposed
  // letters, another case) stands in for another's.
  if (typeof v !== "string") return null;
  const name = v.normalize("NFC").trim();
  return name !== "" && [...name].length <= max ? name : null;
}

function list(v) {
  // Last.fm answers a one-item list as the item itself.
  if (Array.isArray(v)) return v.filter(isPlainObject);
  return isPlainObject(v) ? [v] : [];
}

function str(v) {
  return typeof v === "string" ? v : "";
}

function int(v) {
  const n = Number(v);
  return Number.isFinite(n) ? Math.trunc(n) : 0;
}

function num(v) {
  const n = Number(v);
  return Number.isFinite(n) ? n : 0;
}

function utf8(s) {
  return new TextEncoder().encode(s);
}

async function sha256Hex(s) {
  return bytesToHex(new Uint8Array(await crypto.subtle.digest("SHA-256", utf8(s))));
}

function base64Url(bytes) {
  let bin = "";
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

function fromBase64Url(s) {
  if (typeof s !== "string" || !/^[A-Za-z0-9_-]+$/.test(s)) return null;
  try {
    const bin = atob(s.replaceAll("-", "+").replaceAll("_", "/") + "=".repeat((4 - (s.length % 4)) % 4));
    return Uint8Array.from(bin, (c) => c.charCodeAt(0));
  } catch {
    return null;
  }
}
