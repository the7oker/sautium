/**
 * sautium-lastfm — the network's one road to Last.fm (LASTFM-WORKER-1; its
 * cache's order, the turns and the buckets, LASTFM-WORKER-2).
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
 *     licence notices kept — and kept in one countable cache: at most 50 MB,
 *     an answer kept whole days from the start of its fetch day, at most 30
 *     and never longer than an upstream Cache-Control or Expires allows
 *     (under a day, not at all), gone 14 days after the day it was last
 *     asked, filled only by a node's request; when it is full, what goes
 *     first is what the fewest keys asked for each byte it holds, aged
 *     (GDSF), and a newcomer enters only if it is asked more for its bytes
 *     than what it would push out (TinyLFU) — popularity counted as keys
 *     answered, once a key a UTC day and none in its first week, in a sketch
 *     of fixed size halved weekly; a second asker of an item on its way
 *     shares the first one's answer, never its refusal;
 *   - the person's own account, through the ticket their node was handed at
 *     the session exchange: the scrobble (batches of at most 50), the
 *     now-playing, the newest listens of their history. The Worker signs
 *     only Last.fm's scrobbling methods, never a read, and only with the
 *     session key the asking node sends; it keeps none of it.
 * One Durable Object (LastfmDesk) holds the network's exact counter — at
 * most 49 000 calls in any 32 days, every call, retry and error counted, in
 * lanes for lookups, history, scrobbles, the session exchange and
 * now-playing — each key's share, the one pace of 0.6 s, the stops
 * (Last.fm's error 26 or 10 stops everything, 33 everything but the
 * scrobbling methods, its 29 backs the pace off, a page that is not the
 * API's holds its own ask back alone until a second, different ask meets one
 * too), and the cache. Each lane
 * fills a bucket at the pace its 32 days allow, a day's worth at most; a lane
 * with no token takes one a full bucket would throw away, charged to that
 * lane's number. The turns go to the persons first — a node says a lookup is
 * a person's with the header `X-Sautium-Ask: person`, held per key past its
 * first week to what a person asks by hand, a restart granting none — then
 * by turns over the keys waiting, the key served going to the back; a
 * background lookup never takes the last quarter of the lookups' bucket. The
 * desk keeps no record of who asked for what: one count per key and lane
 * over the key's own 32 days (never a day of it), the network's count per
 * lane and day and what one lane lent another, each lane's tokens as the
 * whole number its bucket would hold by the end of the hour of its last
 * take, held to a full bucket (never the instant of a take), the cache's answers (lookups only, nobody's in
 * particular, each under exactly what Last.fm was asked, with the day each
 * was last asked), the cache's figures by day, method and how an item was
 * asked, the sketch's counters (hashed, no name in them), the signatures of
 * the last three minutes, and of the session exchange, which one network may
 * make CONNECTS_PER_NETWORK a UTC day: how many each network made that day,
 * and asked,
 * under a keyed hash of its address and the day (never the address, gone
 * within hours of the day's end), and the day's counts of how they ended,
 * no key and no network in them (`connect_days`: what the owner reads to see
 * whether people connect).
 * Workers Logs are off for this Worker (lastfm.toml), and nothing here logs a
 * request's contents. What an answer tells a node of the others is in its
 * share — the level their counts leave it and, once it has spent its share,
 * the first day one of their 32 days ends that would carry it further
 * (`moves_at`, a UTC midnight) — in a kept answer: that the item was asked
 * before, and on which day (`fetched_at`, a UTC midnight); never whose (an
 * answer joined to another's call is said as a hit; a key that keeps asking
 * an item it cannot be served learns when another's ask first kept it, never
 * whose) — and in a wait's `retry_after`: the whole minute of the clock to
 * come back at, a random half-minute more, from one token's time at the
 * lane's pace — never the second a token comes, nor a bucket's level. The
 * persons' claims are bounded per key: keys past their first week can take
 * the persons' reserve between them, each at its claims' pace.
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
const CACHE_CAP_BYTES = 50_000_000;
const CACHE_LIFE_MS = 30 * DAY;
const CACHE_IDLE_MS = 14 * DAY;
const SWEEP_MS = 6 * HOUR;
// What a full cache keeps (GDSF, TinyLFU's admission) reads an item's
// popularity off a Count-Min sketch of fixed size: SKETCH_DEPTH rows of
// SKETCH_WIDTH 16-bit counters (512 KiB), stored in rows of SKETCH_BLOCK
// counters (2 KiB), the rows votes changed written together SKETCH_WRITE_MS
// after the first of them, every counter halved each HALF_LIFE_MS. A key's
// vote for an item counts once a UTC day: the doorkeeper is a Bloom filter of
// DOOR_BITS bits (256 KiB) and DOOR_HASHES hashes, in memory alone. An
// admission reads at most ADMIT_READS answers of the cache. The cache's
// figures are kept COUNTS_KEPT_DAYS.
const SKETCH_DEPTH = 4;
const SKETCH_WIDTH = 65_536;
const SKETCH_BLOCK = 1_024;
const SKETCH_MAX = 65_535;
const SKETCH_WRITE_MS = MINUTE;
const HALF_LIFE_MS = 7 * DAY;
const DOOR_BITS = 2 ** 21;
const DOOR_HASHES = 3;
const ADMIT_READS = 256;
const COUNTS_KEPT_DAYS = 400;
// Each lane's bucket holds this long of its refill. Of the lookups' bucket,
// a background lookup never takes the last PERSON_RESERVE: a person's ask
// may. A key's claim that a person asks is held to PERSON_BURST at once and
// PERSON_PER_DAY a day, and a key born within YOUNG_MS has none.
const BUCKET_MS = DAY;
const PERSON_RESERVE = 0.25;
const PERSON_BURST = 30;
const PERSON_PER_DAY = 120;
// Keys born this recently share at most half of the lookup lane between
// them, claim no person's turn and cast no vote: a wave of fresh keys cannot
// take the network's month, the persons' reserve or the cache.
const YOUNG_MS = 7 * DAY;
// The session exchanges one network may make in a UTC day: an exact IPv4
// address, an IPv6 /48 (addressKey), as the notary counts its codes. The
// lane is small, so no one network takes its day, loans from the other lanes
// included. Five people behind one shared address connect in a day; the sixth
// is told the next. An exchange Last.fm itself failed (a 5xx, a page not its
// API's, its 29) is none of the five, but it is an ask of the lane's: as many
// asks as CONNECT_ASKS_PER_NETWORK, however they end.
const CONNECTS_PER_NETWORK = 5;
const CONNECT_ASKS_PER_NETWORK = 10;
const SCROBBLE_BATCH = 50;
const HISTORY_PAGE = 200;
const HISTORY_BOUND = 5_000;
const TAGS_KEPT = 30;
const SIMILAR_KEPT = 20;

// Each lane's cap in any 32 days (together NETWORK_CAP), a key's share's
// floor and ceiling (the history's follow the bound: one full read, a second
// after a removal, a month of syncs), and how long a request may wait for
// its turn in the pace before it is told when to come back. Split for the
// weeks many people come: some 75 may connect a day. A floor holds for
// cap / min keys at once; past them it is first come, first served, at the
// lane's pace.
const LANES = {
  lookup: { cap: 20_000, min: 60, max: 5_000, waitMs: 10_000 },
  history: { cap: 12_000, waitMs: 10_000 },
  // Its floor is the node's too (lastfm_scrobbles.SHARE_FLOOR): the pace its
  // words promise before this Worker's first word.
  scrobble: { cap: 13_500, min: 60, max: 600, waitMs: 20_000 },
  // The session exchange, apart from the scrobbles: a key whose scrobble
  // share is spent still connects — the connection that sends what waits.
  connect: { cap: 2_500, min: 10, max: 20, waitMs: 20_000 },
  nowplaying: { cap: 1_000, min: 0, max: 1_000, waitMs: 2_000 },
};
// Error 33 (Pro is gone) stops these; the scrobbling methods go on.
const READ_LANES = new Set(["lookup", "history"]);
// A person is waiting on these, whoever asks: their turns come before the
// bulk's (the background's lookups, the history).
const PERSON_LANES = new Set(["connect", "scrobble", "nowplaying"]);

// The six methods Last.fm exempts for scrobbling (LASTFM-PROXY-LEGAL-1 § 5.2):
// the only ones a server may sign. This Worker signs three of them.
const EXEMPT_METHODS = new Set([
  "track.scrobble", "track.updateNowPlaying", "track.removeNowPlaying",
  "auth.getSession", "auth.getToken", "auth.getMobileSession",
]);
const SIGNED_METHODS = new Set(["auth.getSession", "track.scrobble", "track.updateNowPlaying"]);

const TICKET_VERSION = "1";
const TICKET_LABEL = "sautium-lastfm-ticket-v1";
const NETWORK_LABEL = "sautium-lastfm-network-v1";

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

async function derivedKey(env, label) {
  const secret = await crypto.subtle.importKey("raw", utf8(env.LASTFM_API_SECRET), { name: "HMAC", hash: "SHA-256" },
                                               false, ["sign"]);
  const derived = await crypto.subtle.sign("HMAC", secret, utf8(label));
  return crypto.subtle.importKey("raw", derived, { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"]);
}

function ticketKey(env) {
  return derivedKey(env, TICKET_LABEL);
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
    const address = addressKey(request.headers.get("CF-Connecting-IP") || "");
    if (!(await env.BRAKE_ADDRESS.limit({ key: address })).success) return busy(60);
    if (paused(env)) return json({ error: "stopped" }, 503);
    const read = await readEnvelope(request);
    if (read.error) return json({ error: read.error }, read.status);
    const who = await admit(read.envelope, url.pathname, env);
    if (who.error) return json({ error: who.error }, who.status);
    const ask = await route.read(who.req, who.pubkey, env);
    if (ask.error) return json({ error: ask.error }, ask.status);
    if (ask.answer) return json(ask.answer);
    // A lookup a person waits for, by the node's word: its own claim, bounded
    // per key at the desk (claim), so it needs no signature. A Worker before
    // this one ignores the header, and a node that sends none is the
    // background.
    const person = ask.lane === "lookup"
      && (request.headers.get("X-Sautium-Ask") || "").trim().toLowerCase() === "person";
    const network = ask.lane === "connect" ? await networkOf(address, env) : null;
    const desk = env.DESK.get(env.DESK.idFromName("desk"));
    return desk.fetch("https://desk/ask", {
      method: "POST",
      body: JSON.stringify({ ...ask, person, network, pubkey: who.pubkey, born: who.born, sig: who.sig, until: who.until }),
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

async function networkOf(address, env) {
  // The network a session exchange came from, as the desk counts it for the
  // UTC day under way: an HMAC of the day and the address under a key derived
  // from the API secret, so the store names no address and one day's network
  // cannot be told in another's.
  const day = Math.floor(Date.now() / DAY);
  const mac = await crypto.subtle.sign("HMAC", await derivedKey(env, NETWORK_LABEL), utf8(`${day}\n${address}`));
  return { day, token: base64Url(new Uint8Array(mac)) };
}

function addressKey(ip) {
  // A network, for the brake and for a session exchange's day: the exact IPv4
  // address, an IPv6 address's /48 (one customer's allocation). Held by the
  // binding for its minute, at the desk only as networkOf hashes it.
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
    // The instance's start: the persons' claims, in memory alone, count from
    // it (claim).
    this.startedAt = Date.now();
    // The last start Last.fm was asked at, and the backoff its rate limit
    // set: kept in storage too while one is armed, so a restart does not
    // forget it.
    this.lastStart = 0;
    this.backoffMs = 0;
    this.backoffUntil = 0;
    // Asks Last.fm answered with a page that is not its API's (pageOf), each
    // held back on its own, and the last of them until Last.fm answers any
    // ask well: a second, different one is a refusal of everyone's.
    this.held = new Map();
    this.odd = null;
    // The window's counts, the network's, each lane's and each lane's by
    // day, in memory: read from storage once a day (the window moves by
    // days), kept with every turn given or given back in between — no
    // request sums the store.
    this.totals = null;
    // Each lane's water level (levelOf), until a call in the lane is counted
    // or given back, or time moves it.
    this.levels = new Map();
    // Lookups on their way upstream, by cache key — the run that answers
    // the first asker and its place in the queue: a second asker of the same
    // item waits for that answer instead of a call of its own.
    this.inflight = new Map();
    // The requests waiting for a turn, by class and then by key, each key's
    // oldest first, the keys in the order of their turns (pick); the one
    // timer that wakes the queue (pump).
    this.waiting = { person: new Map(), bulk: new Map() };
    this.timer = null;
    // Each lane's bucket as last refilled (bucketOf), and, until its first
    // use in this instance, as stored (storeBucket).
    this.buckets = new Map();
    this.stored = new Map();
    // What each key may still claim as a person's (claim): in memory alone,
    // and a key the instance has not seen starts empty at the instance's
    // start, so a restart grants no claim.
    this.persons = new Map();
    // The popularity sketch, read at its first use; its row seeds; its
    // blocks votes changed since the last write, and the one timer that
    // writes them; the doorkeeper of the UTC day under way (vote); GDSF's
    // age, the priority of the last answer the cap pushed out.
    this.sketch = null;
    this.seeds = null;
    this.dirty = new Set();
    this.writeTimer = null;
    this.door = null;
    this.aging = 0;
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
        `CREATE TABLE IF NOT EXISTS backoff (id INTEGER PRIMARY KEY CHECK (id = 1), until INTEGER NOT NULL,
                                             ms INTEGER NOT NULL)`,
        // The cache's figures by UTC day, Last.fm method and how the item was
        // asked (mbid, name, tag): no key, no address, no instant
        `CREATE TABLE IF NOT EXISTS cache_days (day INTEGER NOT NULL, method TEXT NOT NULL, asked TEXT NOT NULL,
                                                hits INTEGER NOT NULL DEFAULT 0, misses INTEGER NOT NULL DEFAULT 0,
                                                not_found INTEGER NOT NULL DEFAULT 0,
                                                evicted INTEGER NOT NULL DEFAULT 0,
                                                refused INTEGER NOT NULL DEFAULT 0,
                                                expired INTEGER NOT NULL DEFAULT 0,
                                                held_bytes INTEGER NOT NULL DEFAULT 0,
                                                PRIMARY KEY (day, method, asked)) WITHOUT ROWID`,
        `CREATE TABLE IF NOT EXISTS sketch (block INTEGER PRIMARY KEY, cells BLOB NOT NULL)`,
        `CREATE TABLE IF NOT EXISTS desk_meta (k TEXT PRIMARY KEY, v NOT NULL) WITHOUT ROWID`,
        `CREATE TABLE IF NOT EXISTS buckets (lane TEXT PRIMARY KEY, tokens INTEGER NOT NULL, hour INTEGER NOT NULL)
           WITHOUT ROWID`,
        // A call one lane served on a token another lane lent it, by day
        `CREATE TABLE IF NOT EXISTS lane_flows (day INTEGER NOT NULL, served TEXT NOT NULL, charged TEXT NOT NULL,
                                                n INTEGER NOT NULL, PRIMARY KEY (day, served, charged)) WITHOUT ROWID`,
        // The session exchanges each network made in a UTC day (networkOf):
        // `asks` every one, `n` those Last.fm did not fail,
        // and how the day's ended, of nobody in particular
        `CREATE TABLE IF NOT EXISTS connect_networks (day INTEGER NOT NULL, network TEXT NOT NULL, n INTEGER NOT NULL,
                                                      asks INTEGER NOT NULL, PRIMARY KEY (day, network)) WITHOUT ROWID`,
        `CREATE TABLE IF NOT EXISTS connect_days (day INTEGER NOT NULL, ended TEXT NOT NULL, n INTEGER NOT NULL,
                                                  PRIMARY KEY (day, ended)) WITHOUT ROWID`,
      ]) this.sql.exec(ddl);
      if (Number(this.meta("schema") ?? 1) < 2) {
        // A desk of before GDSF (LASTFM-WORKER-1's, stamped by none): its
        // answers enter the order as if each had had one asker, and the
        // least recently asked order goes with it. A stamp, never the
        // table's columns read back: the runtime's SQL may refuse a pragma.
        state.storage.transactionSync(() => {
          this.sql.exec("ALTER TABLE cache ADD COLUMN h REAL NOT NULL DEFAULT 0");
          this.sql.exec("UPDATE cache SET h = 1.0 / bytes");
          this.setMeta("schema", 2);
        });
      }
      this.sql.exec("DROP INDEX IF EXISTS cache_used");
      this.sql.exec("CREATE INDEX IF NOT EXISTS cache_h ON cache (h)");
      const armed = this.sql.exec("SELECT until, ms FROM backoff").toArray()[0];
      if (armed) [this.backoffUntil, this.backoffMs] = [armed.until, armed.ms];
      for (const b of this.sql.exec("SELECT lane, tokens, hour FROM buckets").toArray()) this.stored.set(b.lane, b);
      this.aging = Number(this.meta("aging") ?? 0);
      if ((await state.storage.getAlarm()) === null) await state.storage.setAlarm(Date.now() + SWEEP_MS);
    });
  }

  async fetch(request) {
    const ask = await request.json();
    const [status, body] = await this.ask(ask);
    if (ask.lane === "connect") this.countConnect(status, body);
    return json(body, status);
  }

  async alarm() {
    this.sweep(Date.now());
    await this.state.storage.setAlarm(Date.now() + SWEEP_MS);
  }

  async ask(ask) {
    let now = Date.now();
    this.sql.exec("DELETE FROM seen WHERE until < ?", now);
    if (!this.sql.exec("INSERT INTO seen (sig, until) VALUES (?, ?) ON CONFLICT (sig) DO NOTHING RETURNING sig",
                       ask.sig, ask.until).toArray().length) {
      return [409, { error: "replayed" }];
    }
    const stop = this.stopFor(ask.lane);
    if (stop) return [503, { error: "stopped", since: new Date(stop.at).toISOString() }];
    const extra = ask.lane === "history" ? { bound: ask.bound } : {};
    // An item another asker's turn is bringing is that asker's answer — if
    // Last.fm was asked, or the refusal is every asker's alike (a stop, a
    // spent cap) — said as a hit is: a joiner's answer tells no one that
    // another key asks the item now. A refusal of that asker's own — its
    // share, its class's wait — is never another's: the joiner then asks as
    // itself.
    while (ask.cacheKey !== null) {
      const kept = this.cached(ask, now);
      if (kept) return [200, { ...kept, ...extra, cached: true, charged: false, share: this.shareOf(ask, now) }];
      const flight = this.inflight.get(ask.cacheKey);
      if (flight === undefined) break;
      // A person waiting for an item the background waits for lifts that
      // wait to the persons' turns, on the person's own claim — given back
      // if no call comes of it
      const lifted = flight.w.queued && flight.w.cls === "bulk" && this.classOf(ask, now) === "person";
      if (lifted) this.promote(flight.w);
      flight.joiners.push(ask);
      const [status, body, charged = true] = await flight.run;
      now = Date.now();
      if (lifted && !charged) this.unclaim(ask.pubkey);
      if (charged || status === 503) {
        if (status === 200) {
          this.countDay(ask.cacheKey, { hits: 1, not_found: body.lastfm?.error === 6 ? 1 : 0 }, now);
        }
        return [status, { ...body, ...extra, cached: true, charged: false, share: this.shareOf(ask, now) }];
      }
    }
    const refusal = this.heldBack(ask, now) ?? this.admit(ask, now);
    if (refusal) return refusal;
    // The item is in flight from the moment its asker joins the queue: a
    // second asker meanwhile waits for this turn's answer, and votes with it
    const { w, given } = this.turn(ask, now);
    const joiners = [];
    const flight = { w, joiners, run: given.then((refused) => refused ?? this.call(ask, joiners)) };
    if (ask.cacheKey !== null) this.inflight.set(ask.cacheKey, flight);
    try {
      const [status, body, charged = true] = await flight.run;
      return [status, { ...body, ...extra, charged, share: this.shareOf(ask, Date.now()) }];
    } finally {
      if (ask.cacheKey !== null && this.inflight.get(ask.cacheKey) === flight) this.inflight.delete(ask.cacheKey);
    }
  }

  laneOf(name) {
    if (name !== "history") return LANES[name];
    const pages = Math.ceil(historyBound(this.env) / (HISTORY_PAGE - 1));
    return { ...LANES.history, min: pages + 10, max: 2 * pages + 30 };
  }

  admit(ask, now) {
    // The caps, the key's share (and the young keys' half of the lookups)
    // and a session exchange's network, before a request joins the queue.
    // Read again at its turn.
    return this.capped(ask.lane, now) ?? this.overShare(ask, now) ?? this.overNetwork(ask, now);
  }

  overNetwork(ask, now) {
    // A session exchange from a network that made its day's: come back
    // later, `why` for the words, and when the day ends. A 429 as any wait,
    // so a node that knows no `why` holds its connect lane alone.
    if (!ask.network) return null;
    const row = this.sql.exec("SELECT n, asks FROM connect_networks WHERE day = ? AND network = ?",
                              ask.network.day, ask.network.token).toArray()[0];
    if (row === undefined || (row.n < CONNECTS_PER_NETWORK && row.asks < CONNECT_ASKS_PER_NETWORK)) return null;
    const frees = (ask.network.day + 1) * DAY;
    const [status, body] = busy429(frees - now, now);
    return [status, { ...body, why: "network", frees_at: new Date(frees).toISOString() }];
  }

  countConnect(status, body) {
    // How a session exchange ended, for the day's figures: `connected`,
    // `denied` (Last.fm's word on the token), `network` (its network's day
    // made), or the refusal's own name. A copy of one already asked is none.
    if (body.error === "replayed") return;
    const ended = status === 200 ? (body.ok ? "connected" : "denied") : body.why ?? body.error;
    this.sql.exec(`INSERT INTO connect_days (day, ended, n) VALUES (?, ?, 1)
                   ON CONFLICT (day, ended) DO UPDATE SET n = n + 1`, Math.floor(Date.now() / DAY), ended);
  }

  capped(lane, now) {
    // The network's cap, and the lane's unless a full bucket can lend it a
    // token.
    const totals = this.totalsAt(Math.floor(now / DAY));
    if (totals.network < NETWORK_CAP && (this.underCap(lane, now) || this.lender(lane, now) !== null)) return null;
    return this.spent(lane, totals);
  }

  spent(lane, totals) {
    // Free again when the window's oldest day of what is full leaves it.
    const oldest = totals.network >= NETWORK_CAP ? Math.min(...totals.oldest.values()) : totals.oldest.get(lane);
    return [503, { error: "spent", lane, frees_at: new Date((oldest + WINDOW_DAYS + 1) * DAY).toISOString() }];
  }

  overShare(ask, now) {
    const lane = this.laneOf(ask.lane);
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
    return null;
  }

  // -- Turns: who asks Last.fm next ------------------------------------------

  turn(ask, now) {
    // A request waits here for its turn (`w`, its place in the queue):
    // `given` is null when the turn is given, or the answer that ends its wait.
    const cls = this.classOf(ask, now);
    const w = { ask, cls, claimed: cls === "person" && ask.lane === "lookup",
                deadline: now + this.laneOf(ask.lane).waitMs };
    const given = new Promise((resolve) => { w.resolve = resolve; });
    this.enqueue(w);
    this.pump();
    return { w, given };
  }

  classOf(ask, now) {
    // A person's lookup goes with the person lanes, as long as its key is
    // past its first week and may still claim one (claim); a background
    // lookup and the history are the bulk.
    if (PERSON_LANES.has(ask.lane)) return "person";
    return ask.lane === "lookup" && ask.person === true && now - ask.born >= YOUNG_MS && this.claim(ask.pubkey, now)
      ? "person" : "bulk";
  }

  enqueue(w) {
    // At the back of its key's requests; a key not waiting yet, at the back
    // of its class's turns
    const queue = this.waiting[w.cls];
    if (!queue.has(w.ask.pubkey)) queue.set(w.ask.pubkey, []);
    queue.get(w.ask.pubkey).push(w);
    w.queued = true;
  }

  promote(w) {
    // A background wait a person's joins becomes a person's. The joiner's
    // claim pays for it (classOf), and the joiner gives it back if no call
    // comes of it (ask): none is the waiting key's to give back.
    this.unqueue(w);
    w.cls = "person";
    this.enqueue(w);
    this.pump();
  }

  pump() {
    // Give the turns that can be given now, one a pace, and arm the one timer
    // for the next: the pace's next start, a token's arrival, or a waiter's
    // patience ending — whichever comes first while anyone waits.
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
    for (;;) {
      const now = Date.now();
      const start = Math.max(this.lastStart + PACE_MS, this.backoffUntil);
      const waiters = [...this.waiting.person.values(), ...this.waiting.bulk.values()].flat();
      if (!waiters.length) return;
      const stops = new Map();
      let wake = Infinity;
      for (const w of waiters) {
        if (!stops.has(w.ask.lane)) stops.set(w.ask.lane, this.stopFor(w.ask.lane));
        const stop = stops.get(w.ask.lane);
        if (stop) {
          this.answer(w, [503, { error: "stopped", since: new Date(stop.at).toISOString() }]);
          continue;
        }
        const spent = this.capped(w.ask.lane, now);
        if (spent) {
          this.answer(w, spent);
          continue;
        }
        // The soonest its turn could come: told now when that is past its
        // patience, rather than at its end
        const ready = Math.max(start, this.tokenAt(w, now));
        if (ready > w.deadline || now >= w.deadline) {
          this.answer(w, busy429(this.comeBack(w, start, now), now));
          continue;
        }
        wake = Math.min(wake, ready, w.deadline);
      }
      if (wake === Infinity) return;
      if (now < start) {
        this.arm(Math.min(wake, start), now);
        return;
      }
      const pick = this.pick(now);
      if (pick === null) {
        this.arm(wake, now);
        return;
      }
      this.grant(pick, now);
    }
  }

  comeBack(w, start, now) {
    // How long a waiter refused its turn is told to stay away: till the
    // pace's next start, or one token's time at its lane's even pace —
    // never till its bucket's next token, whose instant moves with every
    // turn another key takes and would date them to a run of asks. Deep in
    // the persons' reserve, a background lookup comes back sooner than a
    // token: an ask more, no call.
    const even = this.paceOf(w.ask.lane, now, 0).even;
    return Math.min(HOUR, Math.max(start - now, even > 0 ? 1 / even : HOUR));
  }

  arm(at, now) {
    this.timer = setTimeout(() => this.pump(), Math.max(1, at - now));
  }

  pick(now) {
    // The persons' turns first; within a class, the first key in its turns —
    // a key served goes to their back (grant), one that comes to wait joins
    // there — and that key's oldest request a token can serve: one key alone
    // takes every turn.
    for (const cls of ["person", "bulk"]) {
      for (const own of this.waiting[cls].values()) {
        for (const w of own) {
          const source = this.sourceOf(w, now);
          if (source !== null) return { w, source };
        }
      }
    }
    return null;
  }

  answer(w, [status, body]) {
    // A wait ended with no turn: nothing counted, a person's claim given back.
    this.unqueue(w);
    if (w.claimed) this.unclaim(w.ask.pubkey);
    w.resolve([status, body, false]);
  }

  unqueue(w) {
    const queue = this.waiting[w.cls];
    const own = queue.get(w.ask.pubkey);
    own.splice(own.indexOf(w), 1);
    if (!own.length) queue.delete(w.ask.pubkey);
    w.queued = false;
  }

  grant({ w, source }, now) {
    // The turn, counted when given, before the call: what Last.fm receives,
    // answered or not, is a call. The caps and the key's share are read
    // again — other turns were counted while it waited.
    const ask = w.ask;
    const day = Math.floor(now / DAY);
    const totals = this.totalsAt(day);
    if (totals.network >= NETWORK_CAP || (totals.lanes.get(source) ?? 0) >= this.laneOf(source).cap) {
      this.answer(w, this.spent(source, totals));
      return;
    }
    const refusal = this.overShare(ask, now) ?? this.overNetwork(ask, now);
    if (refusal) {
      this.answer(w, refusal);
      return;
    }
    this.unqueue(w);
    // The key served goes to the back of its class's turns (pick)
    const queue = this.waiting[w.cls];
    const rest = queue.get(ask.pubkey);
    if (rest) {
      queue.delete(ask.pubkey);
      queue.set(ask.pubkey, rest);
    }
    const bucket = this.buckets.get(source);
    bucket.tokens -= 1;
    const since = day - WINDOW_DAYS;
    const started = this.state.storage.transactionSync(() => {
      this.sql.exec(`INSERT INTO lane_calls (lane, day, n) VALUES (?, ?, 1)
                     ON CONFLICT (lane, day) DO UPDATE SET n = n + 1`, source, day);
      if (source !== ask.lane) {
        this.sql.exec(`INSERT INTO lane_flows (day, served, charged, n) VALUES (?, ?, ?, 1)
                       ON CONFLICT (day, served, charged) DO UPDATE SET n = n + 1`, day, ask.lane, source);
      }
      this.storeBucket(source, now);
      if (ask.cacheKey !== null) this.countDay(ask.cacheKey, { misses: 1 }, now);
      if (ask.network) {
        this.sql.exec(`INSERT INTO connect_networks (day, network, n, asks) VALUES (?, ?, 1, 1)
                       ON CONFLICT (day, network) DO UPDATE SET n = n + 1, asks = asks + 1`, ask.network.day, ask.network.token);
      }
      this.sql.exec(`INSERT INTO nodes (pubkey, born) VALUES (?, ?)
                     ON CONFLICT (pubkey) DO UPDATE SET born = excluded.born`, ask.pubkey, ask.born);
      // The key's count, in the lane it asked in, or a new one once its 32 days have ended
      return this.sql.exec(`INSERT INTO node_spend (lane, pubkey, started, n) VALUES (?, ?, ?, 1)
                            ON CONFLICT (lane, pubkey) DO UPDATE SET
                              n = CASE WHEN started > ? THEN n + 1 ELSE 1 END,
                              started = CASE WHEN started > ? THEN started ELSE excluded.started END
                            RETURNING started`, ask.lane, ask.pubkey, day, since, since).one().started;
    });
    this.tally(totals, source, day, 1);
    this.levels.delete(ask.lane);
    this.lastStart = now;
    Object.assign(ask, { day, started, charged: source, claimed: w.claimed });
    w.resolve(null);
  }

  release(ask) {
    // A turn given and not taken — a stop, or the backoff a 29 began, came
    // between the turn and its call: Last.fm was asked nothing, and nothing
    // is counted — on the day the turn counted it — the lent token, the
    // bucket's, a person's claim and the network's exchange included.
    const bucket = this.buckets.get(ask.charged);
    bucket.tokens += 1;
    this.state.storage.transactionSync(() => {
      this.sql.exec("UPDATE lane_calls SET n = n - 1 WHERE lane = ? AND day = ?", ask.charged, ask.day);
      this.sql.exec("UPDATE lane_flows SET n = n - 1 WHERE day = ? AND served = ? AND charged = ?",
                    ask.day, ask.lane, ask.charged);
      this.sql.exec("DELETE FROM lane_flows WHERE day = ? AND served = ? AND charged = ? AND n = 0",
                    ask.day, ask.lane, ask.charged);
      this.sql.exec("UPDATE node_spend SET n = n - 1 WHERE lane = ? AND pubkey = ? AND started = ?",
                    ask.lane, ask.pubkey, ask.started);
      // A count the turn began is no count: the key has none, as before it.
      this.sql.exec("DELETE FROM node_spend WHERE lane = ? AND pubkey = ? AND n = 0", ask.lane, ask.pubkey);
      if (ask.network) {
        this.sql.exec("UPDATE connect_networks SET n = n - 1, asks = asks - 1 WHERE day = ? AND network = ?",
                      ask.network.day, ask.network.token);
      }
      this.storeBucket(ask.charged, Date.now());
      if (ask.cacheKey !== null) this.countDay(ask.cacheKey, { misses: -1 }, ask.day * DAY);
    });
    if (ask.claimed) this.unclaim(ask.pubkey);
    if (this.totals !== null && this.totals.day === ask.day) this.tally(this.totals, ask.charged, ask.day, -1);
    this.levels.delete(ask.lane);
  }

  tally(totals, lane, day, n) {
    totals.network += n;
    totals.lanes.set(lane, (totals.lanes.get(lane) ?? 0) + n);
    if (!totals.days.has(lane)) totals.days.set(lane, new Map());
    totals.days.get(lane).set(day, (totals.days.get(lane).get(day) ?? 0) + n);
    if (!totals.oldest.has(lane)) totals.oldest.set(lane, day);
  }

  // -- Buckets: each lane's pace over its 32 days ----------------------------

  sourceOf(w, now) {
    // The lane whose token serves this request now, or null: its own lane's,
    // above the persons' reserve for a background lookup, while the lane is
    // under its number; else a token a full bucket lends.
    const lane = w.ask.lane;
    const own = this.bucketOf(lane, now);
    if (this.underCap(lane, now) && own.tokens - this.floorOf(w, own) >= 1) return lane;
    return this.lender(lane, now);
  }

  floorOf(w, bucket) {
    // The persons' reserve: a background lookup never takes the last of it.
    return w.ask.lane === "lookup" && w.cls === "bulk" ? bucket.capacity * PERSON_RESERVE : 0;
  }

  tokenAt(w, now) {
    // When a token could serve this request at the soonest, as its own
    // bucket fills: the timer's guess and a refused waiter's `retry_after`.
    if (this.sourceOf(w, now) !== null) return now;
    const own = this.bucketOf(w.ask.lane, now);
    const need = this.floorOf(w, own) + 1;
    if (!this.underCap(w.ask.lane, now) || own.rate <= 0 || need > own.capacity) return Infinity;
    return now + Math.ceil((need - own.tokens) / own.rate);
  }

  underCap(lane, now) {
    return (this.totalsAt(Math.floor(now / DAY)).lanes.get(lane) ?? 0) < this.laneOf(lane).cap;
  }

  lender(lane, now) {
    // Another lane whose bucket is full lends a token its next refill would
    // throw away, charged to that lane's own number: every lane's count and
    // the network's stay within theirs, and the lender keeps a day of its
    // own less that one token.
    for (const name of Object.keys(LANES)) {
      if (name === lane) continue;
      const b = this.bucketOf(name, now);
      if (b.tokens >= 1 && b.tokens >= b.capacity - 1e-9 && this.underCap(name, now)) return name;
    }
    return null;
  }

  bucketOf(lane, now) {
    // The lane's bucket refilled to now, up to its capacity — BUCKET_MS of
    // the lane's even pace (paceOf). In a new instance, what is left now of
    // the level stored (storeBucket); a lane never taken from starts full.
    const kept = this.buckets.get(lane);
    const pace = this.paceOf(lane, now, kept ? kept.tokens : 0);
    const capacity = pace.even * BUCKET_MS;
    if (!kept) {
      const stored = this.stored.get(lane);
      const tokens = stored ? stored.tokens + pace.even * (now - (stored.hour + 1) * HOUR) : capacity;
      this.buckets.set(lane, { tokens: Math.min(capacity, tokens), at: now });
    } else if (now > kept.at) {
      Object.assign(kept, { tokens: Math.min(capacity, kept.tokens + pace.fill * (now - kept.at)), at: now });
    } else kept.tokens = Math.min(capacity, kept.tokens);
    return { tokens: this.buckets.get(lane).tokens, capacity, rate: pace.fill };
  }

  storeBucket(lane, now) {
    // What a take or a give-back leaves, stored as the level the bucket would
    // reach by the end of the UTC hour at the lane's even pace, held to its
    // capacity — a whole number of tokens, under it — and that hour; read
    // back (bucketOf), what is left of it at the instant of the read. Never
    // the instant of the take, which would date the lane's last call (the
    // scrobbles' and the now-playings', a person's listening), nor a
    // fraction, which would date it too. So projected, the level stands
    // nearly still between takes — it drifts only by what the bucket's own
    // filling falls behind the even pace, a 33rd of it — and a take moves it
    // by one whenever in the hour it comes; a full bucket, which fills no
    // more, stores its capacity whatever the minute — only a take in the
    // hour's last token's time shows under it. A read within the hour finds
    // up to an hour's refill less than there was, never more. And no refill
    // is lost to a new instance — the runtime starts one whenever the desk
    // has sat idle, and at a quiet hour nearly every ask meets one:
    // refilling from that start alone would empty every bucket. Read back,
    // the bucket has refilled at the even pace, not at its own (paceOf's
    // `fill`, a little under it as the bucket fills): a little more over the
    // time it sat idle, under every cap.
    const hour = Math.floor(now / HOUR);
    const even = this.paceOf(lane, now, 0).even;
    const level = Math.min(even * BUCKET_MS, this.buckets.get(lane).tokens + even * ((hour + 1) * HOUR - now));
    this.sql.exec(`INSERT INTO buckets (lane, tokens, hour) VALUES (?, ?, ?)
                   ON CONFLICT (lane) DO UPDATE SET tokens = excluded.tokens, hour = excluded.hour`,
                  lane, Math.floor(level), hour);
  }

  paceOf(lane, now, tokens) {
    // The lane's even pace from now on: the fastest at which it would never
    // pass its number in any of the coming days. What the window has left
    // grows as each of its oldest days leaves it, one each midnight, so the
    // pace is the least, over the next 33 midnights, of what will have been
    // left by each over the time until it. The bucket fills at that pace less
    // what its tokens already hold of it (`fill`), so tokens and refill
    // together never outrun the window either. Never a refill at a midnight:
    // the pace moves as the window does, the tokens grow by the instant.
    const day = Math.floor(now / DAY);
    const totals = this.totalsAt(day);
    const byDay = totals.days.get(lane);
    let left = this.laneOf(lane).cap - (totals.lanes.get(lane) ?? 0);
    let even = Infinity;
    let fill = Infinity;
    for (let k = 0; k <= WINDOW_DAYS; k++) {
      if (k > 0) left += byDay?.get(day - WINDOW_DAYS + k - 1) ?? 0;
      const until = (day + k + 1) * DAY - now;
      even = Math.min(even, left / until);
      fill = Math.min(fill, (left - tokens) / until);
    }
    // And past those days, every window is 33 whole days to come: the pace a
    // lane can hold for good. It is the term each midnight brings in, so
    // with it the pace never jumps at one.
    const whole = (WINDOW_DAYS + 1) * DAY;
    const cap = this.laneOf(lane).cap;
    return { even: Math.max(0, Math.min(even, cap / whole)),
             fill: Math.max(0, Math.min(fill, (cap - tokens) / whole)) };
  }

  claim(pubkey, now) {
    // A key's word that a person asks, held to PERSON_BURST at once and
    // PERSON_PER_DAY a day: past it, its ask waits with the background's —
    // above the persons' reserve, by turns — and is never refused for it. A
    // key the instance has not seen has what an empty claim has refilled
    // since the instance started: a restart grants no claim. The bound is a
    // key's, not a crowd's: keys past their first week, each at its claims'
    // pace and within its share, can take the reserve between them, then
    // share the persons' turns with the persons by turns (a limit, said in
    // DATABASE_ARCHITECTURE). An empty claim costs an honest person nothing
    // while the lookups are quiet — the bucket is then above the reserve,
    // and the background's turn comes at once.
    const p = this.persons.get(pubkey) ?? { tokens: 0, at: this.startedAt };
    p.tokens = Math.min(PERSON_BURST, p.tokens + (now - p.at) * PERSON_PER_DAY / DAY);
    p.at = now;
    this.persons.set(pubkey, p);
    if (p.tokens < 1) return false;
    p.tokens -= 1;
    return true;
  }

  unclaim(pubkey) {
    const p = this.persons.get(pubkey);
    if (p) p.tokens = Math.min(PERSON_BURST, p.tokens + 1);
  }

  // -- The window and the shares ---------------------------------------------

  totalsAt(day) {
    // The window's counts, the network's, each lane's and each lane's by
    // day, and each lane's oldest counted day, as of this day: read from
    // storage when the day turns (and a new instance's first ask), kept with
    // every turn given or given back in between.
    if (this.totals !== null && this.totals.day === day) return this.totals;
    const totals = { day, network: 0, lanes: new Map(), oldest: new Map(), days: new Map() };
    for (const r of this.sql.exec("SELECT lane, day, n FROM lane_calls WHERE day >= ? AND n > 0",
                                  day - WINDOW_DAYS).toArray()) {
      this.tally(totals, r.lane, r.day, r.n);
      totals.oldest.set(r.lane, Math.min(totals.oldest.get(r.lane), r.day));
    }
    this.totals = totals;
    return totals;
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

  // -- Last.fm --------------------------------------------------------------

  async call(ask, joiners) {
    // Its turn, given at the pace's start: the answer, and whether Last.fm
    // was asked — a turn given back unasked is no charge. A stop, or the
    // backoff a 29 began, that came between the turn and this call holds
    // for it too.
    try {
      const stop = this.stopFor(ask.lane);
      if (stop) {
        this.release(ask);
        return [503, { error: "stopped", since: new Date(stop.at).toISOString() }, false];
      }
      const now = Date.now();
      if (this.backoffUntil > now) {
        this.release(ask);
        return [...busy429(this.backoffUntil - now, now), false];
      }
      const held = this.heldBack(ask, now);
      if (held) {
        this.release(ask);
        return [...held, false];
      }
      return await this.asked(ask, joiners);
    } finally {
      // What the answer changed — a stop, a backoff — answers the waiting now
      this.pump();
    }
  }

  heldBack(ask, now) {
    // An ask whose last answer was not the API's, while it is held: the
    // same word again, nothing asked.
    const held = this.held.get(itemOf(ask));
    return held !== undefined && held.until > now ? this.pageOf(ask, held, now) : null;
  }

  pageOf(ask, held, now) {
    // What an ask is told of a page that is not the API's. A lookup's is a
    // word on the item, under no code of Last.fm's (0): the node marks that
    // artist or tag and goes on to the next, where a wait would stand its
    // whole lane at the one name. A person's own ask waits: nothing of it is
    // lost.
    if (ask.cacheKey === null) return busy429(held.until - now, now);
    return [200, { ok: false, lastfm: { error: 0, message: "Last.fm did not answer this one as its API does" } }];
  }

  async asked(ask, joiners) {
    const started = Date.now();
    const answer = await upstream(ask, this.env);
    const now = Date.now();
    // A call that left before the backoff now armed — another call's 29
    // came while it was on its way — answers within that backoff's episode:
    // its 29 doubles nothing, its success ends nothing, and the turns
    // waiting are told to come back once the backoff is over.
    const fresh = started >= this.backoffUntil;
    if (answer.kind === "stop") {
      this.sql.exec(`INSERT INTO stops (kind, at, code) VALUES (?, ?, ?)
                     ON CONFLICT (kind) DO UPDATE SET at = excluded.at, code = excluded.code`,
                    answer.code === 33 ? "reads" : "all", now, answer.code);
      return [503, { error: "stopped", since: new Date(now).toISOString() }];
    }
    if (ask.network && ["refused", "page", "transient"].includes(answer.kind)) {
      // Last.fm's own failure, not the network's exchange
      this.sql.exec("UPDATE connect_networks SET n = n - 1 WHERE day = ? AND network = ?",
                    ask.network.day, ask.network.token);
    }
    const item = itemOf(ask);
    if (answer.kind === "page" && fresh) {
      const ms = longer(this.held.get(item)?.ms ?? 0);
      if (this.odd === null || this.odd === item) {
        // One ask's: what it holds may be the cause, so it waits alone, twice
        // as long each time. Nobody else's is held for it.
        this.odd = item;
        const held = { until: now + ms, ms };
        this.held.set(item, held);
        return this.pageOf(ask, held, now);
      }
      // A second, different one: everyone waits, and it twice as long as they
      // do, or it would be the first ask after the wait and begin the next.
      this.held.set(item, { until: now + 2 * longer(this.backoffMs), ms });
    }
    if (answer.kind === "refused" || answer.kind === "page") {
      if (fresh) this.backoffMs = longer(this.backoffMs);
      this.backoffUntil = Math.max(this.backoffUntil, now + this.backoffMs);
      this.sql.exec(`INSERT INTO backoff (id, until, ms) VALUES (1, ?, ?)
                     ON CONFLICT (id) DO UPDATE SET until = excluded.until, ms = excluded.ms`,
                    this.backoffUntil, this.backoffMs);
      return busy429(this.backoffUntil - now, now);
    }
    if (answer.kind === "transient") return [502, { error: "upstream" }];
    if (fresh) {
      this.odd = null;
      this.held.delete(item);
    }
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
      this.countDay(ask.cacheKey, { not_found: 1 }, now);
    } else {
      const data = SHAPES[ask.shape](answer.doc);
      if (ask.shape === "session") {
        if (!data.username || !data.sk) return [502, { error: "upstream" }];
        data.ticket = await mintTicket(this.env, ask.pubkey, data.username, data.sk);
      }
      if (ask.cacheKey === null) return [200, { ok: true, data }];
      body = { ok: true, data };
    }
    // The votes of the asker and of every asker that joined its call, now
    // that Last.fm has answered: before the admission reads the item's
    // popularity, so askers at once count as many
    for (const a of [ask, ...joiners]) this.vote(a, now);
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

  // -- The cache: GDSF, with TinyLFU's admission ------------------------------

  cached(ask, now) {
    // The item's kept answer, a vote for it: null when none is kept.
    const key = ask.cacheKey;
    const row = this.sql.exec("SELECT body, bytes, used, expires FROM cache WHERE k = ?", key).toArray()[0];
    if (!row) return null;
    if (row.expires <= now || row.used <= now - CACHE_IDLE_MS) {
      this.sql.exec("DELETE FROM cache WHERE k = ?", key);
      this.countDay(key, { expired: 1 }, now);
      return null;
    }
    this.vote(ask, now);
    // The 14 days unasked, read in days, and the priority the item's
    // popularity now gives it: a hit writes the day it came, never its
    // instant, at most once a day.
    if (row.used < midnight(now)) {
      this.sql.exec("UPDATE cache SET used = ?, h = ? WHERE k = ?", midnight(now),
                    this.aging + this.popularity(key) / row.bytes, key);
    }
    const body = JSON.parse(row.body);
    this.countDay(key, { hits: 1, not_found: body.lastfm?.error === 6 ? 1 : 0 }, now);
    return body;
  }

  keep(key, body, now, expires) {
    // Into the cache under its priority, GDSF's H = L + popularity × cost /
    // size — the cost one call for every answer, L the priority of the last
    // answer the cap pushed out, so an item asked long ago gives way to one
    // asked as often since. Into a full cache only if its popularity per byte
    // beats that of every answer it would push out (TinyLFU's admission):
    // else not kept, and its asker answered all the same. A priority is
    // written when its answer is kept and at most once a day after (cached),
    // while votes come with every answer: an answer whose votes outran its
    // priority neither goes nor refuses the newcomer — its priority is
    // brought to what its votes give it now, and the walk goes on to the
    // next least. Only an answer whose priority is current refuses one. The
    // walk reads ADMIT_READS answers at most, a refusal past them; what it
    // brought up to date stays, so the next admission reads past it.
    const text = JSON.stringify(body);
    const bytes = utf8(key).byteLength + utf8(text).byteLength;
    const worth = this.popularity(key) / bytes;
    this.state.storage.transactionSync(() => {
      this.sql.exec("DELETE FROM cache WHERE k = ?", key);
      let room = CACHE_CAP_BYTES - this.sql.exec("SELECT coalesce(sum(bytes), 0) AS n FROM cache").one().n;
      if (bytes > room) room += this.drop(now);
      const out = [];
      let after = null;
      let reads = 0;
      while (bytes > room && bytes <= CACHE_CAP_BYTES && reads < ADMIT_READS) {
        const rows = after === null
          ? this.sql.exec("SELECT rowid AS id, k, bytes, h FROM cache ORDER BY h, rowid LIMIT 32").toArray()
          : this.sql.exec(`SELECT rowid AS id, k, bytes, h FROM cache WHERE (h, rowid) > (?, ?)
                           ORDER BY h, rowid LIMIT 32`, after.h, after.id).toArray();
        if (!rows.length) break;
        for (const r of rows) {
          if (bytes <= room || reads >= ADMIT_READS) break;
          reads += 1;
          after = r;
          const live = this.popularity(r.k) / r.bytes;
          if (live < worth) {
            out.push(r);
            room += r.bytes;
          } else if (r.h >= this.aging + live) {
            this.countDay(key, { refused: 1 }, now);
            return;
          } else {
            this.sql.exec("UPDATE cache SET h = ? WHERE k = ?", this.aging + live, r.k);
          }
        }
      }
      if (bytes > room) {
        this.countDay(key, { refused: 1 }, now);
        return;
      }
      for (const r of out) {
        this.sql.exec("DELETE FROM cache WHERE k = ?", r.k);
        this.countDay(r.k, { evicted: 1 }, now);
        this.aging = Math.max(this.aging, r.h);
      }
      if (out.length) this.setMeta("aging", this.aging);
      this.sql.exec("INSERT INTO cache (k, body, bytes, used, expires, h) VALUES (?, ?, ?, ?, ?, ?)",
                    key, text, bytes, midnight(now), expires, this.aging + worth);
    });
  }

  drop(now) {
    // What has outlived its life or its 14 days unasked; the bytes it held.
    const gone = this.sql.exec("DELETE FROM cache WHERE expires <= ? OR used <= ? RETURNING k, bytes",
                               now, now - CACHE_IDLE_MS).toArray();
    for (const r of gone) this.countDay(r.k, { expired: 1 }, now);
    return gone.reduce((sum, r) => sum + r.bytes, 0);
  }

  countDay(key, counts, now) {
    // The cache's figures for the item's method and how it was asked, today.
    const columns = Object.keys(counts).filter((c) => counts[c] !== 0);
    if (!columns.length) return;
    const [method, asked] = sliceOf(key);
    this.sql.exec(`INSERT INTO cache_days (day, method, asked, ${columns.join(", ")})
                   VALUES (?, ?, ?, ${columns.map(() => "?").join(", ")})
                   ON CONFLICT (day, method, asked) DO UPDATE SET
                   ${columns.map((c) => `${c} = ${c} + excluded.${c}`).join(", ")}`,
                  Math.floor(now / DAY), method, asked, ...columns.map((c) => counts[c]));
  }

  // -- Popularity: a Count-Min sketch, one vote per key, item and day ---------

  vote(ask, now) {
    // An item's popularity is how many keys ask it, never how many requests:
    // a key's vote for an item counts once a UTC day, and only an ask that
    // is answered votes — from the cache, or once Last.fm has answered the
    // call it made or joined (asked) — never one refused, at its admission
    // or at its turn; a key in its first week casts none. The doorkeeper that knows whether it has is a Bloom filter
    // in memory alone, salted anew each day — what it held of the day before
    // cannot be read — and never stored: no record of who asked survives the
    // day, or a restart (which lets a key vote once more that day).
    if (now - ask.born < YOUNG_MS) return;
    const day = Math.floor(now / DAY);
    if (this.door === null || this.door.day !== day) {
      this.door = { day, bits: new Uint8Array(DOOR_BITS / 8),
                    seeds: Array.from(crypto.getRandomValues(new Uint32Array(DOOR_HASHES))) };
    }
    const text = `${ask.pubkey}\n${ask.cacheKey}`;
    let fresh = false;
    for (const seed of this.door.seeds) {
      const bit = hash32(text, seed) & (DOOR_BITS - 1);
      const mask = 1 << (bit & 7);
      if (!(this.door.bits[bit >>> 3] & mask)) {
        fresh = true;
        this.door.bits[bit >>> 3] |= mask;
      }
    }
    if (fresh) this.raise(ask.cacheKey);
  }

  raise(key) {
    // One more vote, by conservative update: only the item's least counters
    // rise, so an item that shares a counter with a popular one is overrated
    // less. A counter stops at its largest value.
    const sketch = this.sketchOf();
    const cells = this.cellsOf(key);
    const least = Math.min(...cells.map((i) => sketch[i]));
    if (least >= SKETCH_MAX) return;
    for (const i of cells) {
      if (sketch[i] === least) {
        sketch[i] = least + 1;
        this.dirty.add(Math.floor(i / SKETCH_BLOCK));
      }
    }
    // Written a minute after the first vote of them, together, and at the
    // sweep: a flood of asks costs one write a minute. An instance evicted
    // meanwhile loses up to a minute of votes — an estimate a little short,
    // which nothing counts on.
    if (this.writeTimer === null) this.writeTimer = setTimeout(() => this.writeSketch(), SKETCH_WRITE_MS);
  }

  writeSketch() {
    if (this.writeTimer !== null) clearTimeout(this.writeTimer);
    this.writeTimer = null;
    if (!this.dirty.size) return;
    this.state.storage.transactionSync(() => {
      for (const b of this.dirty) this.writeBlock(b);
    });
    this.dirty.clear();
  }

  popularity(key) {
    // The sketch's estimate of the keys that asked the item: never under the
    // truth, over it only where the item's every row shares a counter.
    const sketch = this.sketchOf();
    return Math.max(1, Math.min(...this.cellsOf(key).map((i) => sketch[i])));
  }

  cellsOf(key) {
    return this.seedsOf().map((seed, row) => row * SKETCH_WIDTH + (hash32(key, seed) & (SKETCH_WIDTH - 1)));
  }

  seedsOf() {
    // The rows' hash seeds: random, kept in the desk, so no asker can aim an
    // item at another's counters; the halving's clock starts with them.
    if (this.seeds === null) {
      let stored = this.meta("sketch_seeds");
      if (stored === null) {
        stored = Array.from(crypto.getRandomValues(new Uint32Array(SKETCH_DEPTH))).join(" ");
        this.setMeta("sketch_seeds", stored);
        this.setMeta("halved_at", Date.now());
      }
      this.seeds = String(stored).split(" ").map(Number);
    }
    return this.seeds;
  }

  sketchOf() {
    if (this.sketch === null) {
      this.sketch = new Uint16Array(SKETCH_DEPTH * SKETCH_WIDTH);
      for (const r of this.sql.exec("SELECT block, cells FROM sketch").toArray()) {
        this.sketch.set(new Uint16Array(new Uint8Array(r.cells).slice().buffer), r.block * SKETCH_BLOCK);
      }
    }
    return this.sketch;
  }

  writeBlock(b) {
    const bytes = SKETCH_BLOCK * Uint16Array.BYTES_PER_ELEMENT;
    this.sql.exec(`INSERT INTO sketch (block, cells) VALUES (?, ?)
                   ON CONFLICT (block) DO UPDATE SET cells = excluded.cells`,
                  b, this.sketch.buffer.slice(b * bytes, (b + 1) * bytes));
  }

  halve(now) {
    // Every counter halved each week: an item's popularity has a half-life
    // of seven days, so last month's favourite gives way to this week's.
    const at = Number(this.meta("halved_at") ?? now);
    const weeks = Math.min(16, Math.floor((now - at) / HALF_LIFE_MS));
    if (weeks < 1) return;
    const sketch = this.sketchOf();
    for (let i = 0; i < sketch.length; i++) sketch[i] >>>= weeks;
    this.state.storage.transactionSync(() => {
      for (const r of this.sql.exec("SELECT block FROM sketch").toArray()) this.writeBlock(r.block);
      this.setMeta("halved_at", at + weeks * HALF_LIFE_MS);
    });
  }

  meta(k) {
    return this.sql.exec("SELECT v FROM desk_meta WHERE k = ?", k).toArray()[0]?.v ?? null;
  }

  setMeta(k, v) {
    this.sql.exec("INSERT INTO desk_meta (k, v) VALUES (?, ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v", k, v);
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
    this.drop(now);
    this.halve(now);
    this.writeSketch();
    // What the cache holds now, by method and how it was asked: the day's
    // last sweep leaves the day's figure
    const held = new Map();
    for (const r of this.sql.exec("SELECT k, bytes FROM cache").toArray()) {
      const slice = sliceOf(r.k).join("\n");
      held.set(slice, (held.get(slice) ?? 0) + r.bytes);
    }
    this.sql.exec("UPDATE cache_days SET held_bytes = 0 WHERE day = ?", day);
    for (const [slice, bytes] of held) {
      const [method, asked] = slice.split("\n");
      this.sql.exec(`INSERT INTO cache_days (day, method, asked, held_bytes) VALUES (?, ?, ?, ?)
                     ON CONFLICT (day, method, asked) DO UPDATE SET held_bytes = excluded.held_bytes`,
                    day, method, asked, bytes);
    }
    this.sql.exec("DELETE FROM cache_days WHERE day < ?", day - COUNTS_KEPT_DAYS);
    this.sql.exec("DELETE FROM lane_flows WHERE day < ?", day - COUNTS_KEPT_DAYS);
    this.sql.exec("DELETE FROM lane_calls WHERE day < ?", day - WINDOW_DAYS);
    this.sql.exec("DELETE FROM node_spend WHERE started <= ?", day - WINDOW_DAYS);
    this.sql.exec("DELETE FROM nodes WHERE pubkey NOT IN (SELECT pubkey FROM node_spend)");
    this.sql.exec("DELETE FROM seen WHERE until < ?", now);
    this.sql.exec("DELETE FROM connect_networks WHERE day < ?", day);
    this.sql.exec("DELETE FROM connect_days WHERE day < ?", day - COUNTS_KEPT_DAYS);
    for (const [item, held] of this.held) {
      if (held.until + BACKOFF_LAST_MS < now) this.held.delete(item);
    }
    // A key whose claim has refilled holds nothing a fresh one would not
    for (const [pubkey, p] of this.persons) {
      if (p.tokens + (now - p.at) * PERSON_PER_DAY / DAY >= PERSON_BURST) this.persons.delete(pubkey);
    }
  }
}

function longer(ms) {
  // The next wait after one of `ms`: the first, then twice as long up to the last
  return Math.min(BACKOFF_LAST_MS, Math.max(BACKOFF_FIRST_MS, ms * 2));
}

function itemOf(ask) {
  // What an ask asks: a lookup's item, or one key's own of a method.
  return ask.cacheKey ?? `${ask.method}|key:${ask.pubkey}`;
}

function midnight(ms) {
  // The UTC day an instant falls in, as its first millisecond
  return Math.floor(ms / DAY) * DAY;
}

function sliceOf(key) {
  // A cache key's Last.fm method and how the item was asked: by MBID, by
  // name, or a tag by its name.
  const bar = key.indexOf("|");
  const method = key.slice(0, bar);
  return [method, method === "tag.getInfo" ? "tag" : key.startsWith("mbid:", bar + 1) ? "mbid" : "name"];
}

function hash32(text, seed) {
  // FNV-1a over the UTF-16 code units from a seed, then MurmurHash3's
  // finaliser: well spread, and fast enough to run at every ask.
  let h = (0x811c9dc5 ^ seed) >>> 0;
  for (let i = 0; i < text.length; i++) h = Math.imul(h ^ text.charCodeAt(i), 0x01000193);
  h ^= h >>> 16;
  h = Math.imul(h, 0x85ebca6b);
  h ^= h >>> 13;
  h = Math.imul(h, 0xc2b2ae35);
  h ^= h >>> 16;
  return h >>> 0;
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
  // One call: {kind: ok | verdict | stop | refused | page | transient}. Every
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
  // Not the API's answer: a block or a challenge meant for everyone, or what
  // this one ask holds (asked tells the two apart).
  if (!response.ok || !isPlainObject(doc)) return { kind: "page" };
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

function busy429(waitMs, now) {
  // When to come back: the whole minute of the clock the wait ends in, and
  // up to half a minute more at random, an hour at most — the same minute
  // whenever in the wait it is asked, so a run of asks reads nothing off
  // its rounding but that minute (comeBack: never a bucket's level).
  const at = Math.ceil((now + waitMs) / MINUTE) * MINUTE;
  const seconds = Math.ceil((at - now) / 1000) + Math.floor(Math.random() * 31);
  return [429, { error: "busy", retry_after: Math.min(HOUR / 1000, Math.max(1, seconds)) }];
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
