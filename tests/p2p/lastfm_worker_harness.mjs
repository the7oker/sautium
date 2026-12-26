// Drives the REAL worker/lastfm.js in Node (LASTFM-WORKER-1): its desk on
// node:sqlite (do_emulation.mjs), the per-address brake as a counter, and
// Last.fm itself faked at `fetch` — no request leaves the process, and no key
// of Last.fm's is used: the harness makes a throwaway key and secret of its
// own, and the fake answers only a request made with them.
//
//   node lastfm_worker_harness.mjs <authority-seed-hex> --scenario <name>
//   node lastfm_worker_harness.mjs <authority-seed-hex> --serve
//
// A scenario prints one JSON object of what it saw. --serve answers HTTP on
// 127.0.0.1 for the node's own client (tests/test_lastfm_worker_client_db.py):
// its first line is {url, authority_pub}; POST /__harness/certify {pubkey}
// signs a certificate for a node key, GET /__harness/upstream is the fake's
// log of calls, POST /__harness/next queues the fake's next answers, POST
// /__harness/vars sets the owner's variables, POST /__harness/clock moves
// the Worker's clock.

import { readFileSync, writeFileSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname, resolve } from "node:path";
import { pathToFileURL, fileURLToPath } from "node:url";
import { createHash, webcrypto } from "node:crypto";
import { DatabaseSync } from "node:sqlite";
import { objectOf } from "./do_emulation.mjs";

// Node's own process warnings (node:sqlite is experimental in Node 22) go to
// stderr, never among the Worker's lines: Node's printer writes through
// console.error, which the privacy scenario captures (below), and whether
// the import's warning comes before or after the capture is a matter of
// ticks. Set before the first await, so no tick runs the printer first.
process.removeAllListeners("warning");
process.on("warning", (w) => process.stderr.write(`${w.name}: ${w.message}\n`));

const { subtle } = webcrypto;
const args = process.argv.slice(2);
const authoritySeedHex = args[0];
const option = (name, fallback = null) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const scenarioName = option("--scenario");
const serveMode = args.includes("--serve");
const here = dirname(fileURLToPath(import.meta.url));
const workerDir = resolve(here, "../../worker");

const hex = (u8) => Buffer.from(u8).toString("hex");
const unhex = (h) => new Uint8Array(Buffer.from(h, "hex"));
const PKCS8_PREFIX = "302e020100300506032b657004220420";
const sha256Hex = (s) => createHash("sha256").update(s, "utf8").digest("hex");
const md5Hex = (s) => createHash("md5").update(s, "utf8").digest("hex");

async function keyFromSeed(seedHex) {
  const priv = await subtle.importKey("pkcs8", unhex(PKCS8_PREFIX + seedHex), { name: "Ed25519" }, true, ["sign"]);
  const jwk = await subtle.exportKey("jwk", priv);
  return { priv, pubHex: hex(Buffer.from(jwk.x, "base64url")) };
}
const newKey = () => keyFromSeed(hex(webcrypto.getRandomValues(new Uint8Array(32))));
const signHex = async (key, bytes) => hex(new Uint8Array(await subtle.sign("Ed25519", key.priv, bytes)));

// Cloudflare's digest takes MD5 (outside WebCrypto, for Last.fm's api_sig);
// Node's does not: the harness lends it, as the runtime has it.
const nodeDigest = subtle.digest.bind(subtle);
subtle.digest = async (algorithm, data) => (String(algorithm?.name ?? algorithm).toUpperCase() === "MD5"
  ? new Uint8Array(createHash("md5").update(Buffer.from(data)).digest()).buffer
  : nodeDigest(algorithm, data));

// The Worker's clock: the run's, plus what a scenario moved it by. A
// scenario's run begins at noon of its UTC day, whatever the machine's hour,
// so a day ends in it only where the scenario says so (B-566: begun in the
// first quarter of an hour of a UTC day, a bucket patched longer than the
// window lent twice). Its time stands while anything runs and, with nothing
// left to run, is the next timer's (played): a pace, a wait and a slow answer
// last what they say, however long the host stood still inside them (B-526:
// on the machine's timers a stall ate a lane's two seconds of turns).
// --serve keeps the machine's clock and timers: the node it answers signs by
// that clock.
const DAY = 86_400_000;
const machineNow = Date.now.bind(Date);
const run = { now: Math.floor(machineNow() / DAY) * DAY + DAY / 2, timers: [], working: 0, begun: 0 };
const runNow = serveMode ? machineNow : () => run.now;
const clock = { offset: 0 };
Date.now = () => runNow() + clock.offset;
if (!serveMode) {
  globalThis.setTimeout = (fn, ms = 0) => {
    const timer = { at: run.now + Math.max(1, Math.ceil(ms)), fn };
    run.timers.push(timer);
    return timer;
  };
  globalThis.clearTimeout = (timer) => { run.timers = run.timers.filter((t) => t !== timer); };
  // WebCrypto is all that runs off the loop here: what is at work is counted
  for (const name of ["digest", "exportKey", "importKey", "sign", "verify"]) {
    const works = subtle[name].bind(subtle);
    subtle[name] = async (...given) => {
      run.working += 1;
      run.begun += 1;
      try { return await works(...given); } finally { run.working -= 1; }
    };
  }
}

async function played(scenario) {
  // A scenario's answer, the timers fired in their order, each once nothing
  // else is left to run: no WebCrypto at work, and none begun in some turns
  // of the loop.
  let over = false;
  const answer = scenario.finally(() => { over = true; });
  while (!over) {
    let seen;
    do {
      seen = run.begun;
      for (let i = 0; i < 3; i++) await new Promise((turned) => setImmediate(turned));
    } while (run.working || run.begun !== seen);
    if (over) break;
    if (!run.timers.length) throw new Error("the scenario waits for what will never come");
    const next = run.timers.reduce((a, b) => (b.at < a.at ? b : a));
    clearTimeout(next);
    run.now = Math.max(run.now, next.at);
    next.fn();
  }
  return answer;
}
const nowS = () => Math.floor(Date.now() / 1000);
const WINDOW = 32;

// The module under test, with the test authority in birth.js and, where a
// scenario asks, its constants made small: each patch names the exact line
// it replaces, so a drift in the Worker fails here, loudly.
const authority = await keyFromSeed(authoritySeedHex);
const birthSrc = readFileSync(join(workerDir, "birth.js"), "utf-8");
const birthTest = birthSrc.replace(/const TRUSTED_AUTHORITIES = \[\n  "[0-9a-f]{64}",\n\];/,
                                   `const TRUSTED_AUTHORITIES = [\n  "${authority.pubHex}",\n];`);
if (birthTest === birthSrc) throw new Error("TRUSTED_AUTHORITIES pattern not found");
let src = readFileSync(join(workerDir, "lastfm.js"), "utf-8");
function patch(line, replacement) {
  if (!src.includes(line)) throw new Error(`pattern not found: ${line}`);
  src = src.replace(line, replacement);
}
patch('from "./birth.js";', 'from "./birth.mjs";');
if (!args.includes("--real-pace")) patch("const PACE_MS = 600;", "const PACE_MS = 2;");
const patches = JSON.parse(option("--patch", "{}"));
for (const [line, replacement] of Object.entries(patches)) patch(line, replacement);
const tmpDir = mkdtempSync(join(tmpdir(), "sautium-lastfm-"));
writeFileSync(join(tmpDir, "birth.mjs"), birthTest);
writeFileSync(join(tmpDir, "lastfm.mjs"), src);
const birth = await import(pathToFileURL(join(tmpDir, "birth.mjs")).href);
const workerModule = await import(pathToFileURL(join(tmpDir, "lastfm.mjs")).href);
// Loaded, the copies are spent: every run makes a folder of its own.
rmSync(tmpDir, { recursive: true, force: true });
const worker = workerModule.default;

// ---------------------------------------------------------------------------
// Last.fm, faked
// ---------------------------------------------------------------------------

const TEST_KEY = hex(webcrypto.getRandomValues(new Uint8Array(16)));
const TEST_SECRET = hex(webcrypto.getRandomValues(new Uint8Array(16)));
const IMAGE = (size) => ({ "#text": `https://lastfm.freetls.fastly.net/i/u/${size}/0123456789abcdef.png`, size });
const IMAGES = [IMAGE("34s"), IMAGE("64s"), IMAGE("174s"), IMAGE("300x300")];
const LICENCE = 'User-contributed text is available under the Creative Commons By-SA License; additional terms may apply.';
const UNKNOWN = "Nobody Known";
const USER = "Alice-LFM";
const GOOD_TOKEN = "token-granted";
// The fake's sessions, as Last.fm would hold them: key -> username.
const sessions = new Map();
const upstream = { calls: [], next: [], down: false, headers: {} };
// The fake account's listens, newest first, three minutes apart.
const HISTORY_SIZE = Number(option("--history", "1200"));
const T0 = Math.floor(runNow() / 1000) - 600;
const listens = Array.from({ length: HISTORY_SIZE }, (_, i) => ({
  uts: T0 - i * 180, artist: `Artist ${i % 37}`, title: `Song ${i}`, album: i % 5 ? `Album ${i % 11}` : "",
  artistMbid: i % 2 ? "0383dadf-2a4e-4d10-a46a-e9e041da8eb3" : "",
}));

function signatureOk(params) {
  const names = Object.keys(params).filter((k) => k !== "format" && k !== "callback" && k !== "api_sig").sort();
  return params.api_sig === md5Hex(names.map((k) => k + params[k]).join("") + TEST_SECRET);
}

// A spelling of a name no page of Last.fm's is under — padded, its letters
// decomposed: Last.fm answers it as another name, "not found" here.
const variant = (name) => name !== name.trim() || name !== name.normalize("NFC");

function lastfmAnswer(params) {
  // What Last.fm's API answers, in its JSON shape — images and all.
  if (params.api_key !== TEST_KEY) return [403, { error: 10, message: "Invalid API key" }];
  const fail = (code, message, status = 200) => [status, { error: code, message, links: [] }];
  switch (params.method) {
    case "artist.getInfo": {
      const name = params.artist ?? "Artist By Mbid";
      if (name === UNKNOWN || variant(name)) return fail(6, "The artist you supplied could not be found", 404);
      return [200, { artist: {
        name: name.toUpperCase() === "ABBA" ? "ABBA" : name, mbid: params.mbid ?? "d87e52c5-bb8d-4da8-b941-9f4928627dc8",
        url: `https://www.last.fm/music/${encodeURIComponent(name)}`, image: IMAGES, streamable: "0", ontour: "0",
        stats: { listeners: "123456", playcount: "7890123" },
        similar: { artist: [{ name: "Someone Else", url: "https://www.last.fm/music/Someone+Else", image: IMAGES }] },
        tags: { tag: [{ name: "pop", url: "https://www.last.fm/tag/pop" }] },
        bio: { links: { link: { "#text": "", rel: "original", href: "https://last.fm/music/x/+wiki" } },
               published: "01 Jan 2020, 00:00",
               summary: `${name} is a band. <a href="https://www.last.fm/music/${encodeURIComponent(name)}">Read more on Last.fm</a>`,
               content: `${name} is a band from somewhere, and its story is long. ${LICENCE}` },
      } }];
    }
    case "artist.getTopTags": {
      const name = params.artist ?? "Artist By Mbid";
      if (name === UNKNOWN) return fail(6, "The artist you supplied could not be found");
      return [200, { toptags: { tag: Array.from({ length: 40 }, (_, i) => ({
        count: 100 - i, name: `tag ${i}`, url: `https://www.last.fm/tag/tag+${i}` })), "@attr": { artist: name } } }];
    }
    case "artist.getSimilar": {
      const name = params.artist ?? "Artist By Mbid";
      if (name === UNKNOWN) return fail(6, "The artist you supplied could not be found");
      const n = Math.min(Number(params.limit || 100), 25);
      return [200, { similarartists: { artist: Array.from({ length: n }, (_, i) => ({
        name: `Like ${name} ${i}`, mbid: i % 2 ? "" : "f59c5520-5f46-4d2c-b2c4-822eabf53419", match: String(1 - i / 50),
        url: `https://www.last.fm/music/Like+${i}`, image: IMAGES, streamable: "0" })), "@attr": { artist: name } } }];
    }
    case "tag.getInfo":
      if (variant(params.tag)) return fail(6, "Tag not found");
      return [200, { tag: { name: params.tag, total: 10, reach: 5,
        wiki: { summary: `${params.tag} is a genre. <a href="https://www.last.fm/tag/${params.tag}">Read more on Last.fm</a>`,
                content: `${params.tag} is a genre with a long story. ${LICENCE}` } } }];
    case "user.getRecentTracks": {
      if (params.user !== USER) return fail(6, "User not found");
      if (params.sk !== undefined || params.api_sig !== undefined) return fail(13, "a read is never signed here");
      const to = params.to === undefined ? Infinity : Number(params.to);
      const from = params.from === undefined ? -Infinity : Number(params.from);
      // Last.fm's range: `from` and after it, strictly before `to` (the
      // node's walk re-reads its page's oldest second with to = oldest + 1)
      const range = listens.filter((l) => l.uts < to && l.uts >= from);
      const page = range.slice(0, Number(params.limit)).map((l) => ({
        artist: { mbid: l.artistMbid, "#text": l.artist }, streamable: "0", image: IMAGES,
        mbid: "", album: { mbid: "", "#text": l.album }, name: l.title,
        url: "https://www.last.fm/music/x/_/y", date: { uts: String(l.uts), "#text": "01 Jan 2026, 00:00" } }));
      if (params.to === undefined) {
        page.unshift({ artist: { mbid: "", "#text": "Now Artist" }, name: "Playing Now", image: IMAGES,
                       album: { mbid: "", "#text": "" }, "@attr": { nowplaying: "true" } });
      }
      return [200, { recenttracks: { track: page.length === 1 ? page[0] : page,
        "@attr": { user: USER, totalPages: "1", page: "1", perPage: params.limit, total: String(range.length) } } }];
    }
    case "auth.getSession": {
      if (!signatureOk(params)) return fail(13, "Invalid method signature supplied");
      if (params.token !== GOOD_TOKEN) return fail(14, "Unauthorized Token - This token has not been authorized");
      const key = hex(webcrypto.getRandomValues(new Uint8Array(16)));
      sessions.set(key, USER);
      return [200, { session: { name: USER, key, subscriber: 0 } }];
    }
    case "track.scrobble": {
      if (!signatureOk(params)) return fail(13, "Invalid method signature supplied");
      if (!sessions.has(params.sk)) return fail(9, "Invalid session key - Please re-authenticate");
      const n = Object.keys(params).filter((k) => k.startsWith("timestamp[")).length;
      return [200, { scrobbles: { scrobble: Array.from({ length: n }, (_, i) => ({
        artist: { corrected: "0", "#text": params[`artist[${i}]`] }, track: { corrected: "0", "#text": params[`track[${i}]`] },
        timestamp: params[`timestamp[${i}]`], ignoredMessage: { code: i === 1 && n > 2 ? "1" : "0", "#text": "" } })),
        "@attr": { accepted: n > 2 ? n - 1 : n, ignored: n > 2 ? 1 : 0 } } }];
    }
    case "track.updateNowPlaying":
      if (!signatureOk(params)) return fail(13, "Invalid method signature supplied");
      if (!sessions.has(params.sk)) return fail(9, "Invalid session key - Please re-authenticate");
      return [200, { nowplaying: { artist: { corrected: "0", "#text": params.artist }, ignoredMessage: { code: "0" } } }];
    default:
      return fail(3, "Invalid Method - No method with that name in this package");
  }
}

globalThis.fetch = async (url, init) => {
  if (String(url) !== "https://ws.audioscrobbler.com/2.0/") throw new Error(`unexpected fetch ${url}`);
  const params = Object.fromEntries(new URLSearchParams(init.body));
  upstream.calls.push({ at: Date.now(), method: init.method, params,
                        headers: Object.fromEntries(Object.entries(init.headers).map(([k, v]) => [k.toLowerCase(), v])) });
  if (upstream.down) throw new TypeError("fetch failed: connect ECONNREFUSED");
  const forced = upstream.next.shift();
  // An answer Last.fm is slow to give: its call is still on its way while
  // the next turns start
  if (forced?.delayMs) await new Promise((resolve) => setTimeout(resolve, forced.delayMs));
  if (forced && (forced.body !== undefined || forced.text !== undefined)) {
    return new Response(forced.text ?? JSON.stringify(forced.body),
                        { status: forced.status ?? 200, headers: forced.headers ?? {} });
  }
  const [status, body] = lastfmAnswer(params);
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...upstream.headers } });
};

// Nothing the Worker logs may carry what was asked: every line it writes is
// kept for the privacy scenario to read.
const consoleLines = [];
for (const level of ["log", "info", "warn", "error", "debug"]) {
  console[level] = (...parts) => consoleLines.push(parts.map(String).join(" "));
}
const print = (obj) => process.stdout.write(`${JSON.stringify(obj)}\n`);

// ---------------------------------------------------------------------------
// The Worker's world: its env, its desk, its brake
// ---------------------------------------------------------------------------

const brakeCounts = new Map();
const brake = { limit: Number(option("--brake", "100000")) };
const env = {
  LASTFM_API_KEY: TEST_KEY,
  LASTFM_API_SECRET: TEST_SECRET,
  BRAKE_ADDRESS: {
    async limit({ key }) {
      const c = (brakeCounts.get(key) || 0) + 1;
      brakeCounts.set(key, c);
      return { success: c <= brake.limit };
    },
  },
};
const deskDb = new DatabaseSync(":memory:");
// The desk as it runs most of the time: up for six hours, so every key's
// person's claim has refilled since its instance began (claim). A
// restartDesk() is a new instance, every claim empty.
const UP_MS = 6 * 3_600_000;
clock.offset -= UP_MS;
let desk = objectOf(workerModule.LastfmDesk, deskDb, env);
await desk.ready;
clock.offset += UP_MS;
env.DESK = { idFromName: (name) => name, get: () => desk.stub };
function drain(...lanes) {
  // These lanes' buckets emptied: none of them is full, so none lends
  for (const lane of lanes) {
    desk.obj.bucketOf(lane, Date.now());
    desk.obj.buckets.get(lane).tokens = 0;
  }
}
async function restartDesk() {
  // A new instance on the same storage, as after an eviction: its memory
  // (the pace, the backoff) starts over, its tables stay.
  desk = objectOf(workerModule.LastfmDesk, deskDb, env);
  await desk.ready;
}
// Every table the desk keeps — those it ought to as none when it has not
// made them — a BLOB as its hex
const DESK_TABLES = ["lane_calls", "node_spend", "nodes", "stops", "seen", "cache", "backoff",
                     "cache_days", "sketch", "desk_meta", "buckets", "lane_flows", "connect_networks", "connect_days"];
const tables = () => {
  const made = deskDb.prepare("SELECT name FROM sqlite_master WHERE type = 'table'").all().map((r) => r.name);
  return Object.fromEntries([...new Set([...DESK_TABLES, ...made])].map((t) => [t, made.includes(t)
    ? deskDb.prepare(`SELECT * FROM ${t}`).all()
        .map((r) => Object.fromEntries(Object.entries(r).map(([k, v]) => [k, v instanceof Uint8Array ? hex(v) : v])))
    : []]));
};

// The class the desk gave each lookup it queued, in order: "person" or
// "background" — read where the desk decides it, whatever instance runs.
const classes = [];
const classOf = workerModule.LastfmDesk.prototype.classOf;
if (classOf) {
  workerModule.LastfmDesk.prototype.classOf = function (ask, now) {
    const cls = classOf.call(this, ask, now);
    if (ask.lane === "lookup") classes.push(cls === "person" ? "person" : "background");
    return cls;
  };
}

async function certify(pubHex, { issuedAt = new Date(runNow() - 30 * DAY), signer = authority } = {}) {
  const cert = { v: 4, pubkey: pubHex, issued_at: issuedAt.toISOString().replace(/\.\d{3}Z$/, "Z"), method: "pow",
                 difficulty: 20, params_version: 1, issuer: signer.pubHex };
  cert.sig = await signHex(signer, birth.birthPayload(pubHex, cert));
  return cert;
}
async function newNode(opts) {
  const key = await newKey();
  return { key, cert: await certify(key.pubHex, opts) };
}

async function envelope(node, path, req, { ts = nowS(), signer = node.key, signedPath = path,
                                          nonce = hex(webcrypto.getRandomValues(new Uint8Array(16))) } = {}) {
  const reqText = typeof req === "string" ? req : JSON.stringify(req);
  const sig = await signHex(signer, new TextEncoder().encode(
    `sautium-lastfm:v1:${signedPath}:${ts}:${nonce}:${sha256Hex(reqText)}`));
  return { cert: node.cert, ts, nonce, req: reqText, sig };
}

async function raw(path, body, { method = "POST", ip = "203.0.113.9", type = "application/json", person = false } = {}) {
  const init = { method, headers: { "Content-Type": type, "CF-Connecting-IP": ip, ...(person ? { "X-Sautium-Ask": "person" } : {}) } };
  if (body !== undefined) init.body = typeof body === "string" ? body : JSON.stringify(body);
  const res = await worker.fetch(new Request(`https://lastfm.test${path}`, init), env);
  const text = await res.text();
  let parsed;
  try { parsed = JSON.parse(text); } catch { parsed = text; }
  return { status: res.status, body: parsed, headers: Object.fromEntries(res.headers) };
}
const ask = async (node, path, req, opts = {}) => raw(path, await envelope(node, path, req, opts), opts);
const upstreamCount = () => upstream.calls.length;
const callsOf = (method) => upstream.calls.filter((c) => c.params.method === method);

function findImages(value, path = "$") {
  // Every key or string in an answer that is an image or an image's address.
  const found = [];
  if (Array.isArray(value)) value.forEach((v, i) => found.push(...findImages(v, `${path}[${i}]`)));
  else if (value && typeof value === "object") {
    for (const [k, v] of Object.entries(value)) {
      if (/image/i.test(k)) found.push(`${path}.${k}`);
      found.push(...findImages(v, `${path}.${k}`));
    }
  } else if (typeof value === "string" && /fastly\.net|\.(png|jpe?g|gif|webp)\b/i.test(value)) found.push(path);
  return found;
}

async function connect(node, opts = {}) {
  // The person's account through the Worker: the session and its ticket.
  const r = await ask(node, "/v1/auth/session", { token: GOOD_TOKEN }, opts);
  return { username: r.body.data.username, sk: r.body.data.sk, ticket: r.body.data.ticket };
}

// ---------------------------------------------------------------------------
// Scenarios
// ---------------------------------------------------------------------------

const scenarios = {
  async shape() {
    const node = await newNode();
    const info = await ask(node, "/v1/artist/info", { artist: "Abba" });
    const infoCall = upstream.calls.at(-1);
    const byMbid = await ask(node, "/v1/artist/info", { mbid: "d87e52c5-bb8d-4da8-b941-9f4928627dc8" });
    const mbidCall = upstream.calls.at(-1);
    const tags = await ask(node, "/v1/artist/tags", { artist: "Abba" });
    const similar = await ask(node, "/v1/artist/similar", { artist: "Abba" });
    const similarCall = upstream.calls.at(-1);
    const tag = await ask(node, "/v1/tag/info", { tag: "dream pop" });
    const missing = await ask(node, "/v1/artist/info", { artist: UNKNOWN });
    const answers = [info, byMbid, tags, similar, tag, missing].map((r) => r.body);
    return {
      keyIsTheWorkers: upstream.calls.every((c) => c.params.api_key === TEST_KEY),
      info: info.body, infoParams: { ...infoCall.params, api_key: "<the worker's>" }, infoHeaders: infoCall.headers, infoMethod: infoCall.method,
      mbidParams: { ...mbidCall.params, api_key: "<the worker's>" }, tags: tags.body, similar: similar.body,
      similarParams: { ...similarCall.params, api_key: "<the worker's>" },
      tag: tag.body, missing: missing.body,
      images: answers.flatMap((a, i) => findImages(a, `answer${i}`)),
      both: (await ask(node, "/v1/artist/info", { artist: "X", mbid: "d87e52c5-bb8d-4da8-b941-9f4928627dc8" })).status,
      neither: (await ask(node, "/v1/artist/info", {})).status,
      list: (await ask(node, "/v1/artist/info", { artist: ["A", "B"] })).status,
      extraField: (await ask(node, "/v1/artist/info", { artist: "A", method: "user.getInfo" })).status,
      badMbid: (await ask(node, "/v1/artist/info", { mbid: "not-an-mbid" })).status,
      search: (await ask(node, "/v1/artist/search", { artist: "A" })).status,
      raw: (await ask(node, "/2.0/", { method: "artist.getInfo", artist: "A" })).status,
      get: (await raw("/v1/artist/info", undefined, { method: "GET" })).status,
      health: await raw("/health", undefined, { method: "GET" }),
      upstreamCalls: upstreamCount(),
    };
  },

  async admission() {
    const node = await newNode();
    const stranger = await keyFromSeed(hex(webcrypto.getRandomValues(new Uint8Array(32))));
    const req = { artist: "Abba" };
    const forged = { ...node, cert: await certify(node.key.pubHex, { signer: stranger }) };
    const tampered = { ...node, cert: { ...node.cert, difficulty: node.cert.difficulty + 1 } };
    const other = await newNode();
    const good = await envelope(node, "/v1/artist/info", req);
    const out = {
      noCert: (await raw("/v1/artist/info", { ts: good.ts, nonce: good.nonce, req: good.req, sig: good.sig })).status,
      foreignAuthority: (await ask(forged, "/v1/artist/info", req)).status,
      tamperedCert: (await ask(tampered, "/v1/artist/info", req)).status,
      otherKeysSignature: (await ask(node, "/v1/artist/info", req, { signer: other.key })).status,
      otherRequestSigned: (await raw("/v1/artist/info", { ...good, req: JSON.stringify({ artist: "Queen" }) })).status,
      otherPathSigned: (await ask(node, "/v1/artist/info", req, { signedPath: "/v1/artist/tags" })).status,
      otherNonceSigned: (await raw("/v1/artist/info", { ...good, nonce: "0".repeat(32) })).status,
      noNonce: (await raw("/v1/artist/info", { cert: good.cert, ts: good.ts, req: good.req, sig: good.sig })).status,
      stale: (await ask(node, "/v1/artist/info", req, { ts: nowS() - 61 })).status,
      staleSays: await ask(node, "/v1/artist/info", req, { ts: nowS() - 3600 }).then((r) => [r.body.error, r.body.now - nowS()]),
      ahead: (await ask(node, "/v1/artist/info", req, { ts: nowS() + 61 })).status,
      notJson: (await raw("/v1/artist/info", "{", {})).status,
      wrongType: (await raw("/v1/artist/info", good, { type: "text/plain" })).status,
      tooLarge: (await raw("/v1/artist/info", { ...good, req: JSON.stringify({ artist: "x".repeat(70_000) }) })).status,
      upstreamBeforeGood: upstreamCount(),
      first: (await raw("/v1/artist/info", good)).status,
      replayed: (await raw("/v1/artist/info", good)).status,
      seen: tables().seen.map((r) => r.until),
      goodTs: good.ts,
    };
    env.DENIED_KEYS = `  ${"ab".repeat(32)}\n${node.key.pubHex.toUpperCase()} `;
    out.denied = (await ask(node, "/v1/artist/info", req)).status;
    out.otherStillServed = (await ask(other, "/v1/artist/info", req)).status;
    delete env.DENIED_KEYS;
    out.upstreamCalls = upstreamCount();
    // The brake: an address over its minute's count is told to wait, before anything is read.
    brake.limit = brakeCounts.get("203.0.113.9") + 1;
    out.underBrake = (await ask(other, "/v1/artist/info", { artist: "Queen" })).status;
    const braked = await ask(other, "/v1/artist/info", { artist: "Queen II" });
    out.braked = [braked.status, braked.body.retry_after, braked.headers["retry-after"]];
    out.otherAddress = (await ask(other, "/v1/artist/info", { artist: "Queen III" }, { ip: "198.51.100.4" })).status;
    out.v6Bucket = [(await ask(other, "/v1/artist/info", { artist: "V6" }, { ip: "2001:db8:1:2::1" })).status,
                    (await ask(other, "/v1/artist/info", { artist: "V6b" }, { ip: "2001:0db8:0001:ffff::9" })).status];
    out.brakeKeys = [...brakeCounts.keys()];
    return out;
  },

  async clock() {
    // Every answer says the Worker's clock: the front's refusals, the
    // brake's, and the desk's answers, Last.fm's verdict among them.
    const node = await newNode();
    const req = { artist: "Abba" };
    const answers = {
      health: await raw("/health", undefined, { method: "GET" }),
      notFound: await raw("/v1/artist/search", {}),
      invalid: await raw("/v1/artist/info", "{", {}),
      stale: await ask(node, "/v1/artist/info", req, { ts: nowS() - 3600 }),
      badRequest: await ask(node, "/v1/artist/info", {}),
      answered: await ask(node, "/v1/artist/info", req),
      verdict: await ask(node, "/v1/artist/info", { artist: UNKNOWN }),
    };
    brake.limit = brakeCounts.get("203.0.113.9");
    answers.braked = await ask(node, "/v1/artist/info", req);
    return Object.fromEntries(Object.entries(answers).map(([k, r]) => [k, [r.status, r.body.now - Date.now() / 1000]]));
  },

  async cache() {
    const [a, b] = [await newNode(), await newNode()];
    const first = await ask(a, "/v1/artist/info", { artist: "Abba" });
    const second = await ask(b, "/v1/artist/info", { artist: "\u3000Abba\ufeff " });
    const out = { first: first.body, second: second.body, callsAfterTwo: upstreamCount() };
    // Asked every 10 days, it lives 30 from its fetch, then is fetched again.
    const cached = async (node, path, req) => (await ask(node, path, req)).body.cached === true;
    for (const day of [10, 20, 29]) {
      clock.offset = day * DAY;
      out[`day${day}`] = await cached(a, "/v1/artist/info", { artist: "Abba" });
    }
    clock.offset = 30 * DAY + 60_000;
    out.day30 = await cached(a, "/v1/artist/info", { artist: "Abba" });
    out.callsAfterMonth = upstreamCount();
    // Unasked for 14 days, it goes — the next ask fetches.
    await ask(a, "/v1/tag/info", { tag: "shoegaze" });
    clock.offset += 13 * DAY;
    out.tagDay13 = await cached(b, "/v1/tag/info", { tag: "shoegaze" });
    clock.offset += 14 * DAY + 60_000;
    const callsBeforeIdle = upstreamCount();
    out.tagAfterIdle = await cached(b, "/v1/tag/info", { tag: "shoegaze" });
    out.idleRefetched = upstreamCount() - callsBeforeIdle;
    // The sweep takes what has expired or idled, and asks Last.fm nothing.
    await ask(a, "/v1/artist/similar", { artist: "Sweep Me" });
    clock.offset += 15 * DAY;
    const beforeSweep = upstreamCount();
    await desk.fire();
    out.sweepCalls = upstreamCount() - beforeSweep;
    out.keysAfterSweep = tables().cache.map((r) => r.k);
    out.alarmAgain = desk.alarm() !== null;
    // A shorter Cache-Control from Last.fm wins, in the whole days it allows
    // from the fetch day's start; under a day nothing is kept; no-store
    // keeps nothing.
    clock.offset += Math.floor(Date.now() / DAY) * DAY + DAY + 21 * 3_600_000 - Date.now();      // 21:00
    upstream.headers = { "Cache-Control": `public, max-age=${3 * 86_400 + 5 * 3_600}` };
    await ask(a, "/v1/artist/tags", { artist: "Three Days" });
    out.threeDaysEnd = tables().cache.find((r) => r.k.includes("Three Days")).expires
      - Math.floor(Date.now() / DAY) * DAY;
    upstream.headers = { "Cache-Control": "public, max-age=3600" };
    await ask(a, "/v1/artist/tags", { artist: "Short Lived" });
    out.shortKept = tables().cache.some((r) => r.k.includes("Short Lived"));
    upstream.headers = { "Cache-Control": "no-store" };
    await ask(a, "/v1/artist/tags", { artist: "Never Kept" });
    out.noStoreKept = tables().cache.some((r) => r.k.includes("Never Kept"));
    upstream.headers = {};
    // Not found is kept like an answer; a transient failure is not.
    await ask(a, "/v1/artist/info", { artist: UNKNOWN });
    const missingAgain = await ask(b, "/v1/artist/info", { artist: UNKNOWN });
    out.missingAgain = missingAgain.body;
    upstream.next.push({ status: 503, text: "<html>busy</html>" });
    out.transient = (await ask(a, "/v1/artist/info", { artist: "Flaky" })).status;
    out.transientKept = tables().cache.some((r) => r.k.includes("Flaky"));
    out.flakyNext = await cached(a, "/v1/artist/info", { artist: "Flaky" });
    // Two asking for the same item at once: one call.
    const before = upstreamCount();
    const [x, y] = await Promise.all([ask(a, "/v1/artist/similar", { artist: "Together" }),
                                      ask(b, "/v1/artist/similar", { artist: "Together" })]);
    out.together = { calls: upstreamCount() - before, charged: [x.body.charged, y.body.charged].sort(),
                     same: JSON.stringify(x.body.data) === JSON.stringify(y.body.data) };
    out.bytesOk = tables().cache.every((r) => r.bytes === Buffer.byteLength(r.k) + Buffer.byteLength(r.body));
    out.usedAreDays = tables().cache.every((r) => r.used % DAY === 0);
    return out;
  },

  async probe() {
    // Two items fetched the same day, at 03:10 and at 21:50, each asked
    // again every ten days: both answered a second before the midnight 30
    // days on, both missed at it — a node asking an item until its first
    // miss learns the day it was fetched, and no more.
    const node = await newNode();
    const day = Math.floor(runNow() / DAY) * DAY;
    const at = async (ms, artist) => {
      clock.offset = ms - runNow();
      return (await ask(node, "/v1/artist/info", { artist })).body;
    };
    const items = [["Early Probe", 3 * 3_600_000 + 10 * 60_000], ["Late Probe", 21 * 3_600_000 + 50 * 60_000]];
    const stamps = [];
    for (const [artist, t] of items) {
      const body = await at(day + t, artist);
      stamps.push([body.fetched_at, body.expires_at]);
    }
    for (const d of [10, 20]) for (const [artist] of items) await at(day + d * DAY + 12 * 3_600_000, artist);
    const end = day + 30 * DAY;
    const before = [];
    for (const [artist] of items) before.push((await at(end - 1000, artist)).cached === true);
    const atEnd = [];
    for (const [artist] of items) atEnd.push((await at(end, artist)).cached === true);
    return { day, stamps, before, atEnd };
  },

  async counter() {
    // --patch makes the network's cap 12: every call counts, errors and retries too.
    const node = await newNode();
    const day0 = Math.floor(Date.now() / DAY);
    const statuses = [];
    upstream.next.push({ status: 200, body: { error: 8, message: "Operation failed - try again" } });
    upstream.next.push({ status: 502, text: "<html>bad gateway</html>" });
    statuses.push((await ask(node, "/v1/artist/info", { artist: "Retry Me" })).status);
    statuses.push((await ask(node, "/v1/artist/info", { artist: "Retry Me" })).status);
    upstream.down = true;
    statuses.push((await ask(node, "/v1/artist/info", { artist: "Retry Me" })).status);
    upstream.down = false;
    for (let i = 0; statuses.length < 14; i++) statuses.push((await ask(node, "/v1/artist/info", { artist: `Count ${i}` })).status);
    const counted = tables().lane_calls.reduce((s, r) => s + r.n, 0);
    const refused = await ask(node, "/v1/artist/info", { artist: "One Too Many" });
    const callsAtCap = upstreamCount();
    const cachedStill = (await ask(node, "/v1/artist/info", { artist: "Count 0" })).body.cached === true;
    const scrobbleAtCap = (await ask(node, "/v1/auth/session", { token: GOOD_TOKEN })).status;
    env.NETWORK_CAP = "1000000";
    const raisedByVariable = (await ask(node, "/v1/artist/info", { artist: "Variable" })).status;
    delete env.NETWORK_CAP;
    // A call counts for the day under way and the 32 after it: still a
    // minute before the midnight that ends them — the sweep run and the desk
    // started again from its tables then — and gone at it.
    const frees = Date.parse(refused.body.frees_at);
    clock.offset = frees - 60_000 - runNow();
    await desk.fire();
    await restartDesk();
    const lastMinute = (await ask(node, "/v1/artist/info", { artist: "Not Yet" })).status;
    clock.offset = frees - runNow();
    const after = await ask(node, "/v1/artist/info", { artist: "Next Window" });
    return { day0, statuses, counted, upstreamAtCap: callsAtCap, refused: refused.body, refusedStatus: refused.status,
             cachedStill, scrobbleAtCap, raisedByVariable, lastMinute, afterWindow: after.status,
             nodeRows: tables().node_spend };
  },

  async lanes() {
    // --patch: the lookup lane's cap 5, a key's share in it at least 2,
    // buckets of 40 days (never binding before a cap); persons' lookups, so
    // the bucket's reserve is theirs. A fills the lane; B and C, two lookups
    // each, are lent a token each by a lane whose bucket is full, charged to
    // that lane; D finds none full and the lane spent. The others keep theirs.
    const [a, b, c, d] = [await newNode(), await newNode(), await newNode(), await newNode()];
    const lookups = [];
    let i = 0;
    for (const [node, n] of [[a, 5], [b, 2], [c, 2], [d, 1]]) {
      for (let k = 0; k < n; k++) {
        const r = await ask(node, "/v1/artist/tags", { artist: `Lane ${i++}` }, { person: true });
        lookups.push([r.status, r.body.error ?? null, r.body.charged ?? null]);
      }
    }
    const session = await connect(d);
    const history = await ask(d, "/v1/history", { session });
    const scrobble = await ask(d, "/v1/scrobble", { session, scrobbles: [{ artist: "A", track: "T", timestamp: nowS() - 60 }] });
    const t = tables();
    return { lookups, history: history.status, scrobble: scrobble.status,
             lanes: Object.fromEntries(t.lane_calls.map((r) => [r.lane, r.n])),
             flows: t.lane_flows.map((r) => [r.served, r.charged, r.n]),
             spends: t.node_spend.map((r) => [r.lane, r.n]),
             flowColumns: t.lane_flows.length ? Object.keys(t.lane_flows[0]).sort() : [] };
  },

  async shares() {
    // --patch: lookup lane cap 100, a share between 5 and 60. A takes its
    // ceiling alone; with C live (one call), B's share is what is left over
    // the two of them; C then fills the lane.
    const [a, b, c] = [await newNode(), await newNode(), await newNode()];
    let i = 0;
    const take = async (node) => {
      for (;;) {
        const r = await ask(node, "/v1/artist/info", { artist: `Share ${i++}` });
        if (r.status !== 200) return r;
      }
    };
    const spentBy = (node) => tables().node_spend.filter((r) => r.pubkey === node.key.pubHex).reduce((s, r) => s + r.n, 0);
    const aStop = await take(a);
    await ask(c, "/v1/artist/info", { artist: `Share ${i++}` });
    const bStop = await take(b);
    const cStop = await take(c);
    const cachedForSpent = (await ask(a, "/v1/artist/info", { artist: "Share 0" })).body.cached === true;
    return { aStop: [aStop.status, aStop.body], bStop: [bStop.status, bStop.body], cStop: [cStop.status, cStop.body],
             spent: { a: spentBy(a), b: spentBy(b), c: spentBy(c) }, cachedForSpent,
             day0: Math.floor(Date.now() / DAY) };
  },

  async renews() {
    // A key's word on its share holds until its own 32 days end: one call
    // today, one ten days on, one past its 32 days — and what the store
    // holds of the key meanwhile.
    const [node, other] = [await newNode(), await newNode()];
    const day0 = Math.floor(Date.now() / DAY);
    const rows = () => tables().node_spend.filter((r) => r.pubkey === node.key.pubHex);
    const first = (await ask(node, "/v1/artist/info", { artist: "Renew 0" })).body.share;
    const otherCached = (await ask(other, "/v1/artist/info", { artist: "Renew 0" })).body.share;
    clock.offset = 10 * DAY;
    const later = (await ask(node, "/v1/artist/info", { artist: "Renew 1" })).body.share;
    const rowsAt10 = rows();
    clock.offset = 33 * DAY + 3_600_000;
    const renewed = (await ask(node, "/v1/artist/info", { artist: "Renew 2" })).body.share;
    const rowsAt33 = rows();
    const dayRenewed = Math.floor(Date.now() / DAY);
    clock.offset = 0;
    return { day0, first, otherCached, later, renewed, rowsAt10, rowsAt33, dayRenewed };
  },

  async zero() {
    // --patch: a now-playing share of nothing. A key with no count hears its
    // word again the next day: the level moves with the others' spends.
    const node = await newNode();
    const session = await connect(node);
    const r = await ask(node, "/v1/nowplaying", { session, artist: "A", track: "T" });
    return { status: r.status, body: r.body, day0: Math.floor(Date.now() / DAY) };
  },

  async spellings() {
    // An answer is kept under exactly what Last.fm was asked: a padded or a
    // decomposed spelling is asked composed and trimmed — the string the
    // cache keys — and another case is a question of its own. Last.fm (the
    // fake) answers a padded or decomposed spelling "not found".
    const [a, b] = [await newNode(), await newNode()];
    const before = upstreamCount();
    const nfd = await ask(a, "/v1/artist/info", { artist: "Sigur Ro\u0301s" });
    const padded = await ask(a, "/v1/artist/info", { artist: "\u3000Abba\ufeff\v" });
    const tagPadded = await ask(a, "/v1/tag/info", { tag: " shoegaze\t" });
    const asked = upstream.calls.slice(before).map((c) => c.params.artist ?? c.params.tag);
    const composed = await ask(b, "/v1/artist/info", { artist: "Sigur R\u00f3s" });
    const plain = await ask(b, "/v1/artist/info", { artist: "Abba" });
    const tag = await ask(b, "/v1/tag/info", { tag: "shoegaze" });
    const upper = await ask(b, "/v1/artist/info", { artist: "ABBA" });
    return { asked, answers: [nfd, padded, tagPadded].map((r) => r.body.ok),
             cached: [composed, plain, tag, upper].map((r) => r.body.cached === true),
             composedData: composed.body.data?.name, plainData: plain.body.data?.name,
             upperAsked: upstream.calls.at(-1).params.artist,
             keys: tables().cache.map((r) => r.k).sort() };
  },

  async queued() {
    // --real-pace: five asks at once hold their turns 0.6 s apart. Last.fm's
    // first answer is a 29: the turns still waiting go back unasked. The
    // backoff over, five again, and Last.fm takes a second to give the first
    // its 26: the second has left by then, and the three still waiting meet
    // the stop at their start.
    const node = await newNode();
    const five = (tag) => Promise.all(Array.from({ length: 5 }, (_, i) => ask(node, "/v1/tag/info", { tag: `${tag} ${i}` })));
    const counted = () => tables().lane_calls.reduce((s, r) => s + r.n, 0);
    const spent = () => tables().node_spend.reduce((s, r) => s + r.n, 0);
    upstream.next.push({ status: 200, body: { error: 29, message: "Rate Limit Exceeded" } });
    let calls = upstreamCount();
    const limited = await five("Limited");
    const out = { limited: limited.map((r) => [r.status, r.body.error]), limitedCalls: upstreamCount() - calls,
                  limitedCounted: [counted(), spent()] };
    clock.offset += 31_000;
    upstream.next.push({ status: 403, body: { error: 26, message: "Suspended API key" }, delayMs: 1_000 });
    calls = upstreamCount();
    const stopped = await five("Stopped");
    Object.assign(out, { stopped: stopped.map((r) => [r.status, r.body.error]), stoppedCalls: upstreamCount() - calls,
                         stoppedCounted: [counted(), spent()] });
    return out;
  },

  async overlap() {
    // --real-pace: five asks at once, 0.6 s apart. Last.fm takes a second to
    // answer the first; the second's answer is a 29 at once. The first's
    // success, a call that left before the backoff, ends nothing: the three
    // turns still waiting go back unasked and uncharged. Then, the backoff
    // over, a slow call and a 29 again: the slow one's 29 is the same
    // episode's, doubling nothing; a call after the backoff that draws a
    // 29 doubles it, and one after that answered ends it.
    const node = await newNode();
    const five = (tag) => Promise.all(Array.from({ length: 5 }, (_, i) => ask(node, "/v1/tag/info", { tag: `${tag} ${i}` })));
    const counted = () => tables().lane_calls.reduce((s, r) => s + r.n, 0);
    const kept = () => tables().backoff.map((r) => r.ms);
    const rateLimit = { status: 200, body: { error: 29, message: "Rate Limit Exceeded" } };
    upstream.next.push({ delayMs: 1_000 }, rateLimit);
    let calls = upstreamCount();
    const slow = await five("Slow");
    const out = { slow: slow.map((r) => [r.status, r.body.error ?? null, r.body.charged]),
                  slowCalls: upstreamCount() - calls, slowCounted: counted(), slowKept: kept() };
    clock.offset += 31_000;
    upstream.next.push({ ...rateLimit, delayMs: 1_000 }, rateLimit);
    calls = upstreamCount();
    const both = await five("Both");
    Object.assign(out, { both: both.map((r) => [r.status, r.body.error ?? null, r.body.charged]),
                         bothCalls: upstreamCount() - calls, bothKept: kept() });
    clock.offset += 61_000;
    upstream.next.push(rateLimit);
    const again = await ask(node, "/v1/tag/info", { tag: "Again" });
    Object.assign(out, { again: again.status, againKept: kept() });
    clock.offset += 121_000;
    const after = await ask(node, "/v1/tag/info", { tag: "After" });
    Object.assign(out, { after: after.status, afterKept: kept() });
    return out;
  },

  async reads() {
    // --patch: a lookup share of one. A store of 2 000 keys counting in the
    // lookups; then one node's call, its answer asked again from the cache,
    // and its asks past its share: what each ran, and how SQLite runs it.
    clock.offset = Math.floor(runNow() / DAY) * DAY + DAY / 2 - runNow();
    const day = Math.floor(Date.now() / DAY);
    const spend = deskDb.prepare("INSERT INTO node_spend (lane, pubkey, started, n) VALUES ('lookup', ?, ?, 5)");
    const born = deskDb.prepare("INSERT INTO nodes (pubkey, born) VALUES (?, ?)");
    for (let i = 0; i < 2000; i++) {
      const key = i.toString(16).padStart(64, "0");
      spend.run(key, day - 3);
      born.run(key, Date.now() - 30 * DAY);
    }
    const node = await newNode();
    const plans = async (fn) => {
      desk.sql.trace = [];
      const statuses = await fn();
      const ran = desk.sql.trace;
      desk.sql.trace = null;
      return { statuses, plans: ran.flatMap(([q, params]) => deskDb.prepare(`EXPLAIN QUERY PLAN ${q}`).all(...params)
                                                        .map((r) => r.detail)) };
    };
    const asks = (names) => async () => {
      const out = [];
      for (const artist of names) out.push((await ask(node, "/v1/artist/info", { artist })).status);
      return out;
    };
    return { called: await plans(asks(["Counted"])), firstHit: await plans(asks(["Counted"])),
             hits: await plans(asks(Array(5).fill("Counted"))),
             refused: await plans(asks(["Over 0", "Over 1", "Over 2", "Over 3", "Over 4"])) };
  },

  async boundaries() {
    // --patch: lookup lane cap 100, a share between 5 and 60. A lane's level
    // is kept until time moves it, and not an instant longer. A's 32 days
    // end at tomorrow's start: B, at the share today's level gives it, is
    // refused a second before and served at that instant, with no call
    // counted in between. Then, on a new instance, Y2 is refused while Y1,
    // born six days ago, holds the young keys' half, and served the instant
    // Y1 turns seven days old. Each ask: its status, the word it heard, and
    // whether it summed the lane.
    const day0 = Math.floor(Date.now() / DAY);
    const b = await newNode();
    const spend = deskDb.prepare("INSERT INTO node_spend (lane, pubkey, started, n) VALUES ('lookup', ?, ?, ?)");
    const born = deskDb.prepare("INSERT INTO nodes (pubkey, born) VALUES (?, ?)");
    spend.run("a".repeat(64), day0 - 31, 70);
    born.run("a".repeat(64), Date.now() - 40 * DAY);
    spend.run(b.key.pubHex, day0, 30);
    born.run(b.key.pubHex, Date.parse(b.cert.issued_at));
    let i = 0;
    const at = async (node, ms) => {
      if (ms !== null) clock.offset = ms - runNow();
      desk.sql.trace = [];
      const r = await ask(node, "/v1/artist/info", { artist: `Boundary ${i++}` });
      const summed = desk.sql.trace.some(([q]) => q.includes("FROM node_spend WHERE lane = ? AND started > ?"));
      desk.sql.trace = null;
      return { status: r.status, word: r.body.share ?? null, young: r.body.young ?? null, summed };
    };
    const out = { first: await at(b, null), before: await at(b, (day0 + 1) * DAY - 1000),
                  after: await at(b, (day0 + 1) * DAY) };
    await restartDesk();
    const y1 = "c".repeat(64);
    const now1 = Date.now();
    spend.run(y1, day0 + 1, 50);
    born.run(y1, now1 - 6 * DAY);
    const y2 = await newNode({ issuedAt: new Date(runNow() - 3_600_000) });
    Object.assign(out, { youngFirst: await at(y2, null), youngBefore: await at(y2, now1 + DAY - 1000),
                         youngAfter: await at(y2, now1 + DAY) });
    clock.offset = 0;
    return out;
  },

  async moves() {
    // --patch: lookup lane cap 100, a share between 20 and 60. F has spent
    // its floor's 20 in a crowd that holds the level under it. X's 32 days
    // end tomorrow: the level rises, not past the floor — nothing said of
    // it. The crowd's end two days on carries F: its refusal frees then, and
    // F is served at that instant. Then a crowd whose ends carry F nowhere
    // before its own: no moves_at, the refusal frees at F's own renewal.
    // Then F at the ceiling: X's end tomorrow lifts the level past it, and
    // F's share no further than the ceiling — nothing said either. Last, G,
    // born an hour ago, at its share with another young key: the young keys'
    // half full holds G past the crowd's end — its refusal frees at its
    // week's end.
    const f = await newNode();
    const fBorn = Date.parse(f.cert.issued_at);
    const plant = async (rows) => {
      for (const t of ["node_spend", "nodes"]) deskDb.exec(`DELETE FROM ${t}`);
      const spend = deskDb.prepare("INSERT INTO node_spend (lane, pubkey, started, n) VALUES ('lookup', ?, ?, ?)");
      const born = deskDb.prepare("INSERT INTO nodes (pubkey, born) VALUES (?, ?)");
      for (const [key, started, n, at] of rows) {
        spend.run(key, started, n);
        born.run(key, at);
      }
      await restartDesk();
    };
    const seed = (day, crowdStarted, young = []) => {
      const old = Date.now() - 40 * DAY;
      return plant([["a".repeat(64), day - 31, 40, old], [f.key.pubHex, day, 20, fBorn],
                    ...[1, 2, 3, 4, 5].map((k) => [String(k).repeat(64), crowdStarted, 10, old]), ...young]);
    };
    let i = 0;
    const at = async (ms, node = f) => {
      if (ms !== null) clock.offset = ms - runNow();
      const r = await ask(node, "/v1/artist/info", { artist: `Moves ${i++}` });
      return { status: r.status, word: r.body.share ?? null, frees: r.body.frees_at ?? null };
    };
    const day0 = Math.floor(Date.now() / DAY);
    await seed(day0, day0 - 30);
    const out = { day0, refused: await at(null), dayBefore: await at((day0 + 2) * DAY - 1000),
                  served: await at((day0 + 2) * DAY) };
    const day2 = Math.floor(Date.now() / DAY);
    await seed(day2, day2);
    Object.assign(out, { day2, never: await at(null) });
    await plant([["a".repeat(64), day2 - 31, 30, Date.now() - 40 * DAY], [f.key.pubHex, day2, 60, fBorn]]);
    Object.assign(out, { ceiling: await at(null) });
    clock.offset = 0;
    const g = await newNode({ issuedAt: new Date(runNow() - 3_600_000) });
    const gBorn = Date.parse(g.cert.issued_at);
    const day3 = Math.floor(Date.now() / DAY);
    await seed(day3, day3 - 30, [[g.key.pubHex, day3, 20, gBorn], ["9".repeat(64), day3, 30, Date.now() - DAY]]);
    const youngHeld = await at(null, g);
    Object.assign(out, { day3, youngHeld, youngFreesAfterBirthDays: (Date.parse(youngHeld.frees) - gBorn) / DAY });
    return out;
  },

  async young() {
    // --patch: lookup lane cap 100, a share between 5 and 40; keys born this week share half the lane.
    const [y1, y2] = [await newNode({ issuedAt: new Date(runNow() - DAY) }), await newNode({ issuedAt: new Date(runNow() - DAY) })];
    const old = await newNode();
    let i = 0;
    const take = async (node) => {
      let n = 0;
      for (;;) {
        const r = await ask(node, "/v1/artist/info", { artist: `Young ${i++}` });
        if (r.status !== 200) return [n, r.body];
        n += 1;
      }
    };
    const [n1] = await take(y1);
    const [n2, refusal] = await take(y2);
    const [nOld] = await take(old);
    return { young1: n1, young2: n2, refusal, old: nOld,
             refusalFreesAfterBirthDays: (Date.parse(refusal.frees_at) - Date.parse(y2.cert.issued_at)) / DAY };
  },

  async pace() {
    // The real 0.6 s, four calls asked at once: the starts the desk gave
    // them, and Last.fm's receipt of each.
    const node = await newNode();
    const names = ["Pace 1", "Pace 2", "Pace 3", "Pace 4"];
    const starts = [];
    const upstreamFetch = globalThis.fetch;
    globalThis.fetch = (url, init) => {
      starts.push(desk.obj.lastStart);
      return upstreamFetch(url, init);
    };
    await Promise.all(names.map((artist) => ask(node, "/v1/artist/info", { artist })));
    globalThis.fetch = upstreamFetch;
    const gaps = (times) => times.slice(1).map((t, k) => t - times[k]);
    return { gaps: gaps(starts), receiptGaps: gaps(upstream.calls.map((c) => c.at)) };
  },

  async busy() {
    // --real-pace: twelve now-playings at once, a lane that waits at most 2 s
    // for its turn — those further out are told when to come back, and cost nothing.
    const node = await newNode();
    const session = await connect(node);
    const many = await Promise.all(Array.from({ length: 12 }, (_, i) => ask(node, "/v1/nowplaying",
      { session, artist: `Busy ${i}`, track: "T" })));
    return { statuses: many.map((r) => r.status), busy: many.filter((r) => r.status === 429).map((r) => r.body),
             counted: tables().lane_calls.filter((r) => r.lane === "nowplaying").reduce((s, r) => s + r.n, 0),
             nowPlayingCalls: callsOf("track.updateNowPlaying").length };
  },

  async networks() {
    // Session exchanges, each of a key of its own. One address asks nine at
    // once with tokens Last.fm refuses, then one it takes; newcomers from
    // other addresses connect all the while; an IPv6 /48 is one network.
    const today = () => newNode({ issuedAt: new Date(runNow() - 3_600_000) });
    const exchange = async (ip, token = GOOD_TOKEN) => {
      const r = await ask(await today(), "/v1/auth/session", { token }, { ip });
      return [r.status, r.body.ok ?? null, r.body.why ?? null];
    };
    const calls = () => callsOf("auth.getSession").length;
    const out = {};
    const crowd = [];
    for (let i = 0; i < 9; i++) crowd.push(today());
    const nodes = await Promise.all(crowd);
    const burst = await Promise.all(nodes.map((n, i) => ask(n, "/v1/auth/session", { token: `made-up ${i}` },
                                                            { ip: "203.0.113.9" })));
    out.burst = burst.map((r) => r.status);
    out.burstCalls = calls();
    // With the lane's own bucket empty too: a loan is no way round
    drain("connect");
    const sixth = await ask(await today(), "/v1/auth/session", { token: GOOD_TOKEN }, { ip: "203.0.113.9" });
    out.sixth = { status: sixth.status, ...sixth.body, now: undefined };
    out.midnight = new Date((Math.floor(Date.now() / DAY) + 1) * DAY).toISOString();
    out.elsewhere = await exchange("198.51.100.7");
    out.lent = tables().lane_flows.map((r) => [r.served, r.n]);
    await restartDesk();
    out.afterRestart = await exchange("203.0.113.9");
    // Its other asks are nobody's concern here
    out.lookup = (await ask(await today(), "/v1/artist/info", { artist: "Anyone" }, { ip: "203.0.113.9" })).status;
    desk.obj.buckets.clear();
    desk.obj.stored.clear();
    out.v6 = [];
    for (let i = 1; i <= 6; i++) out.v6.push((await exchange(`2001:db8:7:${i}::${i}`))[2]);
    out.otherV6 = await exchange("2001:db8:8::1");
    out.days = tables().connect_days.map((r) => [r.ended, r.n]);
    out.networks = tables().connect_networks.map((r) => r.n).sort();
    out.columns = [Object.keys(tables().connect_networks[0]).sort(), Object.keys(tables().connect_days[0]).sort()];
    out.calls = [calls(), tables().lane_calls.reduce((sum, r) => sum + r.n, 0) - callsOf("artist.getInfo").length];
    const yesterday = tables().connect_networks.map((r) => r.network);
    clock.offset += DAY;
    out.nextDay = await exchange("203.0.113.9");
    out.sameToken = tables().connect_networks.filter((r) => r.day === Math.floor(Date.now() / DAY))
      .some((r) => yesterday.includes(r.network));
    await desk.fire();
    out.swept = [tables().connect_networks.length, new Set(tables().connect_days.map((r) => r.day)).size];
    return out;
  },

  async newcomers() {
    // A day of ten newcomers, each at an address of their own, hours apart —
    // and, with --stranger, one address asking every twenty seconds with keys
    // it goes on making. How many connect.
    const today = () => newNode({ issuedAt: new Date(runNow() - 3_600_000) });
    const stranger = args.includes("--stranger");
    const keys = [];
    for (let i = 0; i < 20; i++) keys.push(await today());
    let connected = 0;
    let asked = 0;
    for (let i = 0; i < 10; i++) {
      for (let k = 0; stranger && k < 60; k++) {
        clock.offset += 20_000;
        await ask(keys[asked++ % keys.length], "/v1/auth/session", { token: `made-up ${asked}` }, { ip: "203.0.113.9" });
      }
      if (!stranger) clock.offset += 60 * 20_000;
      const r = await ask(await today(), "/v1/auth/session", { token: GOOD_TOKEN }, { ip: `198.51.100.${i + 1}` });
      if (r.status === 200) connected += 1;
    }
    return { connected, asked, calls: callsOf("auth.getSession").length,
             days: Object.fromEntries(tables().connect_days.map((r) => [r.ended, r.n])) };
  },

  async networkGivenBack() {
    // A stop between an exchange's turn and its call: the turn goes back, its
    // network's count with it.
    const node = await newNode();
    const grant = desk.obj.grant;
    desk.obj.grant = function (pick, now) {
      grant.call(this, pick, now);
      deskDb.prepare("INSERT INTO stops (kind, at, code) VALUES ('all', ?, 26)").run(Date.now());
    };
    const r = await ask(node, "/v1/auth/session", { token: GOOD_TOKEN });
    delete desk.obj.grant;
    return { answer: [r.status, r.body.error], calls: upstreamCount(), networks: tables().connect_networks.map((c) => c.n),
             days: tables().connect_days.map((c) => [c.ended, c.n]) };
  },

  async networkFailures() {
    // Last.fm failing the exchanges themselves: none of the network's five,
    // and as many asks as one network has, however they end.
    const exchange = async () => {
      const r = await ask(await newNode(), "/v1/auth/session", { token: GOOD_TOKEN }, { ip: "203.0.113.9" });
      return [r.status, r.body.why ?? null];
    };
    const row = () => tables().connect_networks.map((r) => [r.n, r.asks]);
    const out = { failed: [] };
    for (let i = 0; i < 5; i++) {
      upstream.next.push({ status: 503, text: "<html>down</html>" });
      out.failed.push(await exchange());
    }
    upstream.next.push({ status: 200, body: { error: 29, message: "Rate limit exceeded" } });
    out.limited = await exchange();
    clock.offset += 61_000;
    out.after = row();
    out.up = await exchange();
    out.upRow = row();
    for (let i = 0; i < 3; i++) {
      upstream.next.push({ status: 503, text: "<html>down</html>" });
      await exchange();
    }
    out.atTheAsks = row();
    const calls = upstreamCount();
    out.eleventh = await exchange();
    out.eleventhCalls = upstreamCount() - calls;
    return out;
  },

  async oddPage() {
    // Last.fm answers one ask with a page that is not its API's.
    const page = () => upstream.next.push({ status: 406, text: "<html>Not Acceptable</html>" });
    const [a, b] = [await newNode(), await newNode()];
    const told = (r) => [r.status, r.body.ok ?? null, r.body.lastfm?.error ?? r.body.error ?? null];
    const info = (node, artist) => ask(node, "/v1/artist/info", { artist });
    const out = {};
    const session = await connect(b);
    page();
    out.first = told(await info(a, "Odd One"));
    let calls = upstreamCount();
    out.held = told(await info(b, "Odd One"));
    out.heldCalls = upstreamCount() - calls;
    out.others = [told(await info(b, "Plain One")), told(await info(a, "Plain Two")),
                  (await ask(b, "/v1/scrobble", { session, scrobbles: [{ artist: "A", track: "T", timestamp: nowS() - 60 }] })).status];
    out.backoff = tables().backoff;
    // Held no more, asked again: odd again, held twice as long
    clock.offset += 31_000;
    page();
    out.again = told(await info(b, "Odd One"));
    clock.offset += 31_000;
    calls = upstreamCount();
    out.stillHeld = told(await info(a, "Odd One"));
    out.stillHeldCalls = upstreamCount() - calls;
    clock.offset += 31_000;
    out.wellAtLast = told(await info(a, "Odd One"));
    // A person's own ask waits, alone; another's goes on
    page();
    const scrobble = (node, s) => ask(node, "/v1/scrobble", { session: s, scrobbles: [{ artist: "A", track: "T", timestamp: nowS() - 60 }] });
    const own = await connect(a, { ip: "198.51.100.7" }).catch(() => null);
    out.ownExchange = own;
    out.othersGoOn = (await scrobble(b, session)).status;
    calls = upstreamCount();
    out.ownStillHeld = told(await ask(a, "/v1/auth/session", { token: GOOD_TOKEN }, { ip: "198.51.100.7" }));
    out.ownStillHeldCalls = upstreamCount() - calls;
    // Two different asks, nothing answered well between them: everyone's
    page();
    page();
    out.one = told(await info(a, "Blocked 1"));
    const second = await info(b, "Blocked 2");
    out.two = told(second);
    out.wait = second.body.retry_after;
    calls = upstreamCount();
    out.everyone = told(await info(b, "Plain Three"));
    out.everyoneCalls = upstreamCount() - calls;
    out.kept = tables().backoff.map((r) => r.ms);
    // The backoff over and the block still there: one ask more, twice as long
    clock.offset += 31_000;
    page();
    out.three = told(await info(b, "Blocked 3"));
    out.keptThen = tables().backoff.map((r) => r.ms);
    clock.offset += 61_000;
    out.over = told(await info(b, "Plain Four"));
    out.backoffAfter = tables().backoff;
    // Two odd names of one node: the second waits past everyone's wait, so
    // that wait is not begun again by the ask that ends it
    page();
    page();
    out.twice = [told(await info(a, "Twice 1")), told(await info(a, "Twice 2"))];
    clock.offset += 31_000;
    calls = upstreamCount();
    out.afterTheWait = told(await info(a, "Twice 2"));
    out.afterTheWaitCalls = upstreamCount() - calls;
    out.goesOn = told(await info(a, "Plain Five"));
    out.backoffAtLast = tables().backoff;
    return out;
  },

  async stops() {
    const node = await newNode();
    const session = await connect(node);
    const out = {};
    const scrobble = () => ask(node, "/v1/scrobble", { session, scrobbles: [{ artist: "A", track: "T", timestamp: nowS() - 60 }] });
    // 29: the pace backs off 30 s; a turn that far is refused with its wait, and nothing is asked.
    upstream.next.push({ status: 200, body: { error: 29, message: "Rate Limit Exceeded" } });
    const limited = await ask(node, "/v1/artist/info", { artist: "Limited" });
    let calls = upstreamCount();
    const afterLimit = await ask(node, "/v1/artist/info", { artist: "Limited 2" });
    await restartDesk();
    const afterRestart = await ask(node, "/v1/artist/info", { artist: "Limited 3" });
    out.limited = { first: [limited.status, limited.body.retry_after], next: [afterLimit.status, afterLimit.body.retry_after],
                    afterRestart: afterRestart.status, calls: upstreamCount() - calls, kept: tables().backoff };
    clock.offset += 31_000;
    // The next refusal, with no good answer since, doubles the backoff.
    upstream.next.push({ status: 200, body: { error: 29, message: "Rate Limit Exceeded" } });
    const challenged = await ask(node, "/v1/artist/info", { artist: "Challenged" });
    out.challenge = [challenged.status, challenged.body.retry_after];
    clock.offset += 61_000;
    out.answered = (await ask(node, "/v1/artist/info", { artist: "Answered" })).status;
    out.backoffAfterAnswer = tables().backoff;
    // 33: every read stops; the scrobbling methods go on. It holds across a restart.
    upstream.next.push({ status: 403, body: { error: 33, message: "Pro required" } });
    out.pro = (await ask(node, "/v1/artist/info", { artist: "Pro" })).body;
    await restartDesk();
    calls = upstreamCount();
    out.afterPro = { lookup: (await ask(node, "/v1/tag/info", { tag: "pro" })).status,
                     history: (await ask(node, "/v1/history", { session })).status,
                     scrobble: (await scrobble()).status,
                     nowplaying: (await ask(node, "/v1/nowplaying", { session, artist: "A", track: "T" })).status,
                     session: (await ask(node, "/v1/auth/session", { token: GOOD_TOKEN })).status };
    out.afterProCalls = upstreamCount() - calls;
    // The owner's word lifts it: a LASTFM_RESUMED_AT after the stop; one before it does not.
    env.LASTFM_RESUMED_AT = new Date(Date.now() - DAY).toISOString();
    out.resumedBefore = (await ask(node, "/v1/tag/info", { tag: "pro" })).status;
    env.LASTFM_RESUMED_AT = new Date(Date.now() + 1000).toISOString();
    out.resumedAfter = (await ask(node, "/v1/tag/info", { tag: "pro" })).status;
    delete env.LASTFM_RESUMED_AT;
    out.stillResumed = (await ask(node, "/v1/tag/info", { tag: "pro 2" })).status;
    // 26: everything stops, the scrobbles and the session exchange too.
    upstream.next.push({ status: 403, body: { error: 26, message: "Suspended API key" } });
    out.suspended = (await ask(node, "/v1/artist/info", { artist: "Suspended" })).status;
    calls = upstreamCount();
    out.afterSuspended = { lookup: (await ask(node, "/v1/tag/info", { tag: "x" })).status,
                           scrobble: (await scrobble()).status,
                           session: (await ask(node, "/v1/auth/session", { token: GOOD_TOKEN })).status };
    out.afterSuspendedCalls = upstreamCount() - calls;
    out.stopRows = tables().stops.map((s) => [s.kind, s.code]);
    env.LASTFM_RESUMED_AT = new Date(Date.now() + 1000).toISOString();
    out.liftedFrom26 = (await ask(node, "/v1/tag/info", { tag: "lifted" })).status;
    delete env.LASTFM_RESUMED_AT;
    // 10: an invalid key stops everything as well.
    upstream.next.push({ status: 403, body: { error: 10, message: "Invalid API key" } });
    out.invalidKey = (await ask(node, "/v1/artist/info", { artist: "Bad Key" })).status;
    out.afterInvalidKey = (await ask(node, "/v1/tag/info", { tag: "y" })).status;
    // PAUSED: the owner's brake, every route, nothing asked.
    env.PAUSED = "true";
    calls = upstreamCount();
    out.paused = [(await ask(node, "/v1/tag/info", { tag: "z" })).status, (await scrobble()).status,
                  (await ask(node, "/v1/auth/url", { cb: "http://127.0.0.1:18000/lastfm/auth/callback/n" })).status];
    out.pausedCalls = upstreamCount() - calls;
    delete env.PAUSED;
    env.LASTFM_RESUMED_AT = new Date(Date.now() + 1000).toISOString();
    out.unpaused = (await ask(node, "/v1/tag/info", { tag: "z" })).status;
    delete env.LASTFM_RESUMED_AT;
    // A deploy without its secret asks nothing and records no stop.
    delete env.LASTFM_API_SECRET;
    calls = upstreamCount();
    out.noSecret = (await ask(node, "/v1/tag/info", { tag: "w" })).status;
    out.noSecretCalls = upstreamCount() - calls;
    env.LASTFM_API_SECRET = TEST_SECRET;
    out.stopsAfterNoSecret = tables().stops.length;
    return out;
  },

  async account() {
    const node = await newNode();
    const other = await newNode();
    const out = {};
    const url = await ask(node, "/v1/auth/url", { cb: "http://192.0.2.10:8800/lastfm/auth/callback/abc" });
    out.url = url.body;
    out.urlCarriesWorkerKey = url.body.url.includes(`api_key=${TEST_KEY}&`);
    out.urlCalls = upstreamCount();
    out.badCb = (await ask(node, "/v1/auth/url", { cb: "javascript:alert(1)" })).status;
    out.badToken = (await ask(node, "/v1/auth/session", { token: "token-unknown" })).body;
    const session = await ask(node, "/v1/auth/session", { token: GOOD_TOKEN });
    out.session = session.body;
    const s = { username: session.body.data.username, sk: session.body.data.sk, ticket: session.body.data.ticket };
    const batch = Array.from({ length: 3 }, (_, i) => ({ artist: `Artist ${i}`, track: `Track ${i}`,
      timestamp: nowS() - 600 + i * 200, ...(i === 0 ? { album: "Album", duration: 245 } : {}) }));
    const sent = await ask(node, "/v1/scrobble", { session: s, scrobbles: batch });
    out.scrobbled = sent.body;
    out.scrobbleParams = callsOf("track.scrobble").at(-1).params;
    out.fifty = (await ask(node, "/v1/scrobble", { session: s, scrobbles: Array.from({ length: 50 }, (_, i) => ({
      artist: "A", track: `T${i}`, timestamp: nowS() - 3600 + i })) })).status;
    out.fiftyOne = (await ask(node, "/v1/scrobble", { session: s, scrobbles: Array.from({ length: 51 }, (_, i) => ({
      artist: "A", track: `T${i}`, timestamp: nowS() - 3600 + i })) })).status;
    out.empty = (await ask(node, "/v1/scrobble", { session: s, scrobbles: [] })).status;
    out.extraPlayField = (await ask(node, "/v1/scrobble", { session: s,
      scrobbles: [{ artist: "A", track: "T", timestamp: nowS() - 60, method: "user.getInfo" }] })).status;
    out.nowPlaying = (await ask(node, "/v1/nowplaying", { session: s, artist: "A", track: "T", album: "B", duration: 200 })).body;
    out.nowPlayingParams = callsOf("track.updateNowPlaying").at(-1).params;
    // The ticket is this key's: another key, another session key, another name, a forged one — refused, nothing sent.
    const calls = upstreamCount();
    const one = [{ artist: "A", track: "T", timestamp: nowS() - 60 }];
    out.otherKey = (await ask(other, "/v1/scrobble", { session: s, scrobbles: one })).body;
    out.otherSk = (await ask(node, "/v1/scrobble", { session: { ...s, sk: "f".repeat(32) }, scrobbles: one })).status;
    out.otherName = (await ask(node, "/v1/scrobble", { session: { ...s, username: "Mallory" }, scrobbles: one })).status;
    const forged = `1.${Buffer.alloc(32, 7).toString("base64url")}`;
    out.forged = (await ask(node, "/v1/scrobble", { session: { ...s, ticket: forged }, scrobbles: one })).status;
    out.oldVersion = (await ask(node, "/v1/scrobble", { session: { ...s, ticket: s.ticket.replace(/^1\./, "0.") },
                                                      scrobbles: one })).status;
    out.historyOtherKey = (await ask(other, "/v1/history", { session: s })).status;
    out.refusedCalls = upstreamCount() - calls;
    // A session Last.fm no longer honours: its error passes to the node, nothing stops.
    sessions.delete(s.sk);
    out.revoked = (await ask(node, "/v1/scrobble", { session: s, scrobbles: one })).body;
    out.stopsAfterRevoked = tables().stops.length;
    // Signed: the exempt methods alone, each with Last.fm's signature; the reads never.
    await ask(node, "/v1/artist/info", { artist: "Unsigned" });
    out.signedMethods = [...new Set(upstream.calls.filter((c) => c.params.api_sig).map((c) => c.params.method))].sort();
    out.unsignedWithSk = upstream.calls.filter((c) => !c.params.api_sig && c.params.sk).length;
    out.lanes = Object.fromEntries(tables().lane_calls.map((r) => [r.lane, r.n]));
    return out;
  },

  async history() {
    const node = await newNode();
    const other = await newNode();
    const session = await connect(node);
    const out = {};
    const first = await ask(node, "/v1/history", { session });
    out.first = { status: first.status, total: first.body.data.total, count: first.body.data.listens.length,
                  top: first.body.data.listens[0], bound: first.body.bound, charged: first.body.charged,
                  cachedFlag: first.body.cached, stamps: [first.body.fetched_at, first.body.expires_at],
                  images: findImages(first.body) };
    out.firstParams = callsOf("user.getRecentTracks").at(-1).params;
    const oldest = first.body.data.listens.at(-1).played_at;
    const next = await ask(node, "/v1/history", { session, to: oldest - 1, from: T0 - 400 * 180 });
    out.nextParams = callsOf("user.getRecentTracks").at(-1).params;
    out.next = { count: next.body.data.listens.length, newest: next.body.data.listens[0].played_at };
    const calls = upstreamCount();
    await ask(node, "/v1/history", { session });
    out.notCached = upstreamCount() - calls;
    env.HISTORY_BOUND = "3000";
    out.boundFromVariable = (await ask(node, "/v1/history", { session })).body.bound;
    env.HISTORY_BOUND = "12";
    out.boundTooSmall = (await ask(node, "/v1/history", { session })).body.bound;
    delete env.HISTORY_BOUND;
    // A one-listen page is answered as the item itself.
    const single = await ask(node, "/v1/history", { session, to: T0 + 1, from: T0 });
    out.single = single.body.data.listens.length;
    out.otherAccount = (await ask(other, "/v1/history", { session })).status;
    out.badBound = (await ask(node, "/v1/history", { session, to: "yesterday" })).status;
    out.cacheRows = tables().cache.length;
    return out;
  },

  async gdsf() {
    // --patch makes the cache small (--cache-cap). Day 0: Popular, asked by
    // one key; day 1, by two more. Day 2: Heavy, asked by one key, its name
    // long — its answer some times another's. Days 3 to 8: twelve Singles,
    // two a day, each by one key, past the cap. Day 9: Double, by one key,
    // then a second. All within the 14 days an answer may go unasked; the
    // names of the Singles and of Double alike long, their answers alike
    // heavy.
    const cap = Number(option("--cache-cap"));
    const [a, b, c] = [await newNode(), await newNode(), await newNode()];
    const day0 = Math.floor(runNow() / DAY);
    const on = (d) => { clock.offset = (day0 + d) * DAY + DAY / 2 - runNow(); };
    const held = () => Object.fromEntries(tables().cache.map((r) => [r.k.slice(r.k.indexOf(":") + 1),
                                                                     { bytes: r.bytes, h: r.h, used: r.used }]));
    const snapshots = [];
    const tag = async (node, name) => {
      await ask(node, "/v1/tag/info", { tag: name });
      const rows = held();
      snapshots.push({ asked: name, held: Object.keys(rows),
                       total: Object.values(rows).reduce((sum, r) => sum + r.bytes, 0) });
    };
    const heavy = `Heavy ${"x".repeat(240)}`;
    on(0);
    await tag(a, "Popular");
    on(1);
    await tag(b, "Popular");
    await tag(c, "Popular");
    on(2);
    await tag(a, heavy);
    for (let i = 0; i < 12; i++) {
      on(3 + Math.floor(i / 2));
      await tag(a, `Single ${String(i).padStart(2, "0")}`);
    }
    on(9);
    const before = held();
    const calls = upstreamCount();
    await tag(a, "Double 00");
    const afterOne = held();
    await tag(b, "Double 00");
    const afterTwo = held();
    const counts = tables().cache_days.filter((r) => r.method === "tag.getInfo")
      .reduce((sum, r) => ({ evicted: sum.evicted + r.evicted, refused: sum.refused + r.refused }),
              { evicted: 0, refused: 0 });
    return { cap, heavy, snapshots, before, afterOne, afterTwo, doubleCalls: upstreamCount() - calls, counts,
             aging: Number(tables().desk_meta.find((r) => r.k === "aging")?.v ?? NaN) };
  },

  async sketch() {
    // An item's popularity is the keys that asked it, a key once a UTC day,
    // hit or miss; halved each week; written at the sweep, and kept across a
    // restart. At noon: no ask of a day falls in the next.
    const [a, b] = [await newNode(), await newNode()];
    const key = "artist.getInfo|name:Voted";
    const votes = () => Math.min(...desk.obj.cellsOf(key).map((i) => desk.obj.sketchOf()[i]));
    const day0 = Math.floor(runNow() / DAY);
    const at = (ms) => { clock.offset = day0 * DAY + DAY / 2 + ms - runNow(); };
    const out = {};
    at(0);
    await ask(a, "/v1/artist/info", { artist: "Voted" });
    out.once = votes();
    await ask(a, "/v1/artist/info", { artist: "Voted" });
    out.sameKeySameDay = votes();
    await ask(b, "/v1/artist/info", { artist: "Voted" });
    out.twoKeys = votes();
    at(DAY);
    await ask(a, "/v1/artist/info", { artist: "Voted" });
    out.nextDay = votes();
    out.storedBeforeSweep = tables().sketch.length;
    await desk.fire();
    await restartDesk();
    out.afterRestart = votes();
    at(7 * DAY - 60_000);
    await desk.fire();
    out.beforeAWeek = votes();
    at(7 * DAY + 60_000);
    await desk.fire();
    out.afterAWeek = votes();
    const blocks = tables().sketch;
    out.blocks = blocks.length;
    out.blockBytes = [...new Set(blocks.map((r) => r.cells.length / 2))];
    out.metaKeys = tables().desk_meta.map((r) => r.k).sort();
    out.cells = desk.obj.sketchOf().length;
    return out;
  },

  async counts() {
    // The cache's figures, by day, method and how the item was asked; at
    // noon, so every ask is the same day's.
    clock.offset = Math.floor(runNow() / DAY) * DAY + DAY / 2 - runNow();
    const [a, b] = [await newNode(), await newNode()];
    const mbid = "d87e52c5-bb8d-4da8-b941-9f4928627dc8";
    for (const n of [a, b]) {
      await ask(n, "/v1/artist/info", { artist: "Abba" });
      await ask(n, "/v1/artist/info", { mbid });
      await ask(n, "/v1/artist/info", { artist: UNKNOWN });
    }
    await ask(a, "/v1/tag/info", { tag: "shoegaze" });
    await ask(a, "/v1/artist/tags", { artist: "Abba" });
    await desk.fire();
    const rows = tables().cache_days;
    return { columns: Object.keys(rows[0]).sort(), day: Math.floor(Date.now() / DAY),
             rows: Object.fromEntries(rows.map(({ day, method, asked, ...n }) => [`${method}|${asked}|${day}`, n])),
             held: tables().cache.reduce((s, r) => s + r.bytes, 0) };
  },

  async buckets() {
    // Each lane's even pace on an empty window at noon; across a midnight
    // with the lookups half spent, day after day; a bucket filling by the
    // instant; and what a take stores, read back by a new instance.
    const day = Math.floor(runNow() / DAY);
    clock.offset = day * DAY + DAY / 2 - runNow();
    const lanes = ["lookup", "history", "scrobble", "connect", "nowplaying"];
    const fresh = Object.fromEntries(lanes.map((l) => [l, desk.obj.paceOf(l, Date.now(), 0).even * DAY]));
    const plant = deskDb.prepare("INSERT INTO lane_calls (lane, day, n) VALUES ('lookup', ?, ?)");
    for (let d = day - WINDOW; d <= day; d++) plant.run(d, 500);
    await restartDesk();
    const at = (ms) => desk.obj.paceOf("lookup", ms, 0);
    const midnight = (day + 1) * DAY;
    const around = { before: at(midnight - 1000), after: at(midnight + 1000) };
    clock.offset = midnight + 3_600_000 - runNow();
    const t0 = Date.now();
    const bucket = desk.obj.bucketOf("lookup", t0);
    desk.obj.buckets.get("lookup").tokens = 0;
    const hourLater = desk.obj.bucketOf("lookup", t0 + 3_600_000);
    const node = await newNode();
    // A person's: the bucket is under the persons' reserve
    const asked = (await ask(node, "/v1/artist/info", { artist: "Bucket" }, { person: true })).status;
    const stored = tables().buckets.find((r) => r.lane === "lookup") ?? null;
    const takeHour = Math.floor(Date.now() / 3_600_000);
    // A full bucket, a take at the hour's fifth minute and another at its
    // fortieth, the bucket full again before each: what each stores
    const fullTake = async (minute, name) => {
      clock.offset = (takeHour * 60 + minute) * 60_000 - runNow();
      const b = desk.obj.bucketOf("lookup", Date.now());
      desk.obj.buckets.get("lookup").tokens = b.capacity;
      await ask(node, "/v1/artist/info", { artist: name }, { person: true });
      return tables().buckets.find((r) => r.lane === "lookup");
    };
    const full = [await fullTake(5, "Full 5"), await fullTake(40, "Full 40")];
    return { fresh, around, capacity: bucket.capacity, hourLater, asked, stored, takeHour, full,
             fullCapacity: desk.obj.bucketOf("lookup", Date.now()).capacity };
  },

  async idle() {
    // At noon, every other lane empty, so none lends; the lookups' bucket a
    // token and a half over the persons' reserve. A background lookup takes
    // a token. A new instance at once — the runtime starts one whenever the
    // desk sits idle — has none over the reserve for a second; ten minutes
    // on, a new instance again, the refill of those minutes is there for a
    // third.
    const node = await newNode();
    clock.offset = Math.floor(runNow() / DAY) * DAY + DAY / 2 - runNow();
    const others = ["history", "scrobble", "connect", "nowplaying"];
    drain(...others);
    const reserve = desk.obj.bucketOf("lookup", Date.now()).capacity / 4;
    desk.obj.buckets.get("lookup").tokens = reserve + 1.5;
    const lookup = async (name) => (await ask(node, "/v1/artist/info", { artist: name })).status;
    const first = await lookup("Idle 0");
    const left = desk.obj.buckets.get("lookup").tokens;
    const stored = tables().buckets.find((r) => r.lane === "lookup");
    await restartDesk();
    drain(...others);
    const second = await lookup("Idle 1");
    clock.offset += 10 * 60_000;
    await restartDesk();
    drain(...others);
    const now = Date.now();
    const tenLater = desk.obj.bucketOf("lookup", now).tokens;
    const third = await lookup("Idle 2");
    return { reserve, first, second, third, left, stored, tenLater,
             even: desk.obj.paceOf("lookup", now, 0).even, upstream: upstream.calls.map((c) => c.params.artist) };
  },

  async turns() {
    // --real-pace. Two keys, four background lookups each, asked at once:
    // after the first turn they take the turns in alternation. Then one key
    // alone: its four take every turn, a pace apart. Then three background
    // lookups and a person's, asked at once: the person's goes at the first
    // turn it is waiting at — the first or the second, as they reach the desk.
    const [a, b, p] = [await newNode(), await newNode(), await newNode()];
    let before = upstreamCount();
    const both = await Promise.all([...[0, 1, 2, 3].map((i) => ask(a, "/v1/tag/info", { tag: `A ${i}` })),
                                    ...[0, 1, 2, 3].map((i) => ask(b, "/v1/tag/info", { tag: `B ${i}` }))]);
    const order = upstream.calls.slice(before).map((c) => c.params.tag[0]);
    before = upstreamCount();
    const lone = await Promise.all([0, 1, 2, 3].map((i) => ask(a, "/v1/tag/info", { tag: `Lone ${i}` })));
    const starts = upstream.calls.slice(before).map((c) => c.at);
    before = upstreamCount();
    const mixed = await Promise.all([...[0, 1, 2].map((i) => ask(a, "/v1/tag/info", { tag: `Bulk ${i}` })),
                                     ask(p, "/v1/tag/info", { tag: "Person" }, { person: true })]);
    return { statuses: both.map((r) => r.status), order, loneStatuses: lone.map((r) => r.status),
             loneGaps: starts.slice(1).map((t, k) => t - starts[k]), mixedStatuses: mixed.map((r) => r.status),
             mixedOrder: upstream.calls.slice(before).map((c) => c.params.tag) };
  },

  async reserve() {
    // No other lane's bucket full, so none lends; the lookups' bucket a token
    // and a half over its persons' reserve. One after another: a background
    // lookup (served), a second (at the reserve: told when a token over it
    // comes), a person's (served, below the reserve), a second person's
    // (served), a third background one (still at the reserve).
    const [p, q] = [await newNode(), await newNode()];
    drain("history", "scrobble", "connect", "nowplaying");
    const lookup = desk.obj.bucketOf("lookup", Date.now());
    const reserve = lookup.capacity / 4;
    desk.obj.buckets.get("lookup").tokens = reserve + 1.5;
    const steps = [];
    for (const [node, name, person] of [[q, "Background 0", false], [q, "Background 1", false],
                                        [p, "Person 0", true], [p, "Person 1", true], [q, "Background 2", false]]) {
      const r = await ask(node, "/v1/tag/info", { tag: name }, { person });
      steps.push([name, r.status, r.body.error ?? null, r.body.retry_after ?? null,
                  desk.obj.buckets.get("lookup").tokens - reserve]);
    }
    return { reserve, capacity: lookup.capacity, steps, classes, upstream: upstream.calls.map((c) => c.params.tag),
             lent: tables().lane_flows.length };
  },

  async abuse() {
    // One key says "a person" 31 times, one after another: 30 are
    // a person's, the 31st the background's — served all the same. Twelve
    // minutes on, its claim has one more. A new instance grants none: the
    // key's claim starts empty and refills from the instance's start, one
    // more twelve minutes on. A key born this week says it three times: the
    // background's, each.
    const node = await newNode();
    const young = await newNode({ issuedAt: new Date(runNow() - 3_600_000) });
    const claimed = async (who, tag) => (await ask(who, "/v1/tag/info", { tag }, { person: true })).status;
    const statuses = [];
    for (let i = 0; i < 31; i++) {
      const r = await ask(node, "/v1/tag/info", { tag: `Claim ${i}` }, { person: true });
      statuses.push([r.status, r.body.error ?? null]);
    }
    const first = classes.splice(0);
    clock.offset += 12 * 60_000 + 1_000;
    const refilled = [await claimed(node, "Claim 31"), await claimed(node, "Claim 32")];
    const second = classes.splice(0);
    await restartDesk();
    const afterRestart = await claimed(node, "Claim 33");
    const third = classes.splice(0);
    clock.offset += 12 * 60_000 + 1_000;
    const later = await claimed(node, "Claim 34");
    const fourth = classes.splice(0);
    const youngStatuses = [];
    for (let i = 0; i < 3; i++) youngStatuses.push(await claimed(young, `Young ${i}`));
    return { statuses, first, refilled, second, afterRestart, third, later, fourth, youngStatuses,
             youngClasses: classes.splice(0) };
  },

  async hits() {
    // A hit spends nothing: no call, no count, no share, no token of the
    // lane's, no person's claim.
    const node = await newNode();
    await ask(node, "/v1/artist/info", { artist: "Hit Me" }, { person: true });
    const state = () => ({ calls: upstreamCount(), counted: tables().lane_calls.reduce((s, r) => s + r.n, 0),
                           spent: tables().node_spend.reduce((s, r) => s + r.n, 0),
                           tokens: desk.obj.buckets.get("lookup").tokens,
                           claim: desk.obj.persons.get(node.key.pubHex).tokens });
    const before = state();
    const answers = [];
    for (let i = 0; i < 5; i++) answers.push((await ask(node, "/v1/artist/info", { artist: "Hit Me" }, { person: true })).body);
    return { before, after: state(), cached: answers.map((b) => b.cached === true),
             spentWord: answers.map((b) => b.share.spent) };
  },

  async invariants() {
    // --patch: small lanes (--caps), a network cap under their sum
    // (--network), buckets of ten days. 600 asks of every lane, persons' and
    // background's, by three keys, the clock moving up to six hours between
    // them over some 75 days, a seeded draw: after every answer, no lane's
    // count in its window and not the network's passes its number — and,
    // counted again from the store at the end, in no window of 33 days.
    const caps = JSON.parse(option("--caps"));
    const network = Number(option("--network"));
    const nodes = [await newNode(), await newNode(), await newNode()];
    const sessions = [];
    for (const n of nodes) sessions.push(await connect(n));
    let seed = 20261216;
    const draw = () => ((seed = (seed * 1103515245 + 12345) % 2 ** 31) / 2 ** 31);
    const violations = [];
    const statuses = {};
    const counted = () => deskDb.prepare("SELECT lane, day, n FROM lane_calls").all();
    const check = (rows, day, at) => {
      const inside = rows.filter((r) => r.day >= day - WINDOW && r.day <= day);
      const byLane = {};
      for (const r of inside) byLane[r.lane] = (byLane[r.lane] ?? 0) + r.n;
      for (const [lane, n] of Object.entries(byLane)) if (n > caps[lane]) violations.push([at, day, lane, n]);
      const total = inside.reduce((sum, r) => sum + r.n, 0);
      if (total > network) violations.push([at, day, "network", total]);
    };
    for (let i = 0; i < 600; i++) {
      clock.offset += Math.floor(draw() * DAY / 4);
      const k = Math.floor(draw() * nodes.length);
      const [node, session] = [nodes[k], sessions[k]];
      const pick = Math.floor(draw() * 6);
      let r;
      if (pick === 0) r = await ask(node, "/v1/artist/info", { artist: `Inv ${i}` }, { person: true });
      else if (pick === 1) r = await ask(node, "/v1/tag/info", { tag: `Inv ${i}` });
      else if (pick === 2) r = await ask(node, "/v1/history", { session });
      else if (pick === 3) {
        r = await ask(node, "/v1/scrobble", { session, scrobbles: [{ artist: "A", track: `T${i}`, timestamp: nowS() - 60 }] });
      } else if (pick === 4) r = await ask(node, "/v1/nowplaying", { session, artist: "A", track: `T${i}` });
      else r = await ask(node, "/v1/auth/session", { token: GOOD_TOKEN }, { ip: `198.18.${i >> 8}.${i & 255}` });
      statuses[r.status] = (statuses[r.status] ?? 0) + 1;
      check(counted(), Math.floor(Date.now() / DAY), i);
    }
    const rows = counted();
    const days = rows.map((r) => r.day);
    for (let d = Math.min(...days); d <= Math.max(...days) + WINDOW; d++) check(rows, d, "end");
    return { violations, statuses, calls: upstreamCount(), counted: rows.reduce((sum, r) => sum + r.n, 0),
             lent: tables().lane_flows.reduce((sum, r) => sum + r.n, 0),
             days: Math.max(...days) - Math.min(...days) };
  },

  async upgrade() {
    // A desk of LASTFM-WORKER-1's, its cache ordered by the day each answer
    // was last asked, one answer in it, no stamp; the desk of now started on
    // the same storage, then started again; and a new desk, started twice.
    const worker1 = new DatabaseSync(":memory:");
    worker1.exec(`CREATE TABLE cache (k TEXT PRIMARY KEY, body TEXT NOT NULL, bytes INTEGER NOT NULL,
                                      used INTEGER NOT NULL, expires INTEGER NOT NULL)`);
    worker1.exec("CREATE INDEX cache_used ON cache (used)");
    const today = Math.floor(Date.now() / DAY) * DAY;
    worker1.prepare("INSERT INTO cache VALUES (?, ?, ?, ?, ?)").run("tag.getInfo|name:Old", '{"ok":true}', 400,
                                                                     today, today + 10 * DAY);
    const read = (db) => ({
      columns: db.prepare("SELECT name FROM pragma_table_info('cache')").all().map((r) => r.name),
      indexes: db.prepare("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'cache'").all()
        .map((r) => r.name).filter((n) => !n.startsWith("sqlite_")),
      rows: db.prepare("SELECT k, h FROM cache").all(),
      schema: db.prepare("SELECT v FROM desk_meta WHERE k = 'schema'").get()?.v ?? null,
    });
    const twice = async (db) => {
      await objectOf(workerModule.LastfmDesk, db, env).ready;
      const first = read(db);
      await objectOf(workerModule.LastfmDesk, db, env).ready;
      return { first, again: read(db) };
    };
    return { ...(await twice(worker1)), fresh: await twice(new DatabaseSync(":memory:")) };
  },

  async joinShare() {
    // --real-pace; lookups of 100, a key's share at most 60. A key two under
    // its share asks once (the pace's next start is now 0.6 s off), then two
    // items at once: both are admitted and wait, the first is given its
    // turn, the second refused at its own (the share spent). B, another key,
    // asks the second's item while it waits: B's ask is B's.
    const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
    const [a, b] = [await newNode(), await newNode()];
    const day0 = Math.floor(Date.now() / DAY);
    deskDb.prepare("INSERT INTO node_spend (lane, pubkey, started, n) VALUES ('lookup', ?, ?, 58)")
      .run(a.key.pubHex, day0 - 5);
    deskDb.prepare("INSERT INTO nodes (pubkey, born) VALUES (?, ?)").run(a.key.pubHex, Date.parse(a.cert.issued_at));
    const before = upstreamCount();
    await ask(a, "/v1/tag/info", { tag: "Warm" });
    const first = ask(a, "/v1/tag/info", { tag: "First" });
    await sleep(40);
    const second = ask(a, "/v1/artist/info", { artist: "Shared" });
    await sleep(150);
    const joiner = ask(b, "/v1/artist/info", { artist: "Shared" });
    const [one, two, three] = await Promise.all([first, second, joiner]);
    const pick = (r) => ({ status: r.status, error: r.body.error ?? null, charged: r.body.charged,
                           keys: Object.keys(r.body).sort(), spent: r.body.share?.spent ?? null });
    return { a: [pick(one), pick(two)], b: pick(three), calls: upstream.calls.slice(before).map((c) => c.params.method) };
  },

  async joinBulk() {
    // --real-pace. Every other lane empty, so none lends; the lookups' bucket
    // four seconds of refill short of a token over the persons' reserve. A's
    // background lookup waits for it; B's person's lookup of the same item
    // joins A's wait; C's person's lookup of another item, served below the
    // reserve, puts A's token past A's patience.
    const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
    const [a, b, c] = [await newNode(), await newNode(), await newNode()];
    drain("history", "scrobble", "connect", "nowplaying");
    const lookup = desk.obj.bucketOf("lookup", Date.now());
    desk.obj.buckets.get("lookup").tokens = lookup.capacity / 4 + 1 - lookup.rate * 4000;
    const pa = ask(a, "/v1/artist/info", { artist: "Shared" });
    await sleep(200);
    const pb = ask(b, "/v1/artist/info", { artist: "Shared" }, { person: true });
    await sleep(200);
    const rc = await ask(c, "/v1/artist/info", { artist: "Other" }, { person: true });
    const [ra, rb] = await Promise.all([pa, pb]);
    // The same item from the cache, to another key
    const hit = await ask(await newNode(), "/v1/artist/info", { artist: "Shared" });
    const pick = (r) => [r.status, r.body.error ?? null, r.body.charged ?? null];
    const shape = (r) => ({ keys: Object.keys(r.body).sort(), cached: r.body.cached ?? null,
                            charged: r.body.charged });
    return { a: pick(ra), b: pick(rb), c: pick(rc), classes, upstream: upstream.calls.map((x) => x.params.artist),
             joined: shape(rb), hit: shape(hit) };
  },

  async joinVotes() {
    // --real-pace. A first lookup puts the pace's next start 0.6 s off; three
    // keys then ask one new item, a moment apart: one call, the others
    // joining it. The item's popularity as the cache's admission reads it.
    const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
    const [warm, a, b, c] = [await newNode(), await newNode(), await newNode(), await newNode()];
    await ask(warm, "/v1/tag/info", { tag: "Warm" });
    const read = [];
    const keep = desk.obj.keep;
    desk.obj.keep = function (key, ...rest) {
      read.push(this.popularity(key));
      return keep.call(this, key, ...rest);
    };
    const pa = ask(a, "/v1/tag/info", { tag: "Together" });
    await sleep(50);
    const pb = ask(b, "/v1/tag/info", { tag: "Together" });
    await sleep(50);
    const pc = ask(c, "/v1/tag/info", { tag: "Together" });
    const statuses = (await Promise.all([pa, pb, pc])).map((r) => r.status);
    delete desk.obj.keep;
    return { statuses, read, calls: callsOf("tag.getInfo").length };
  },

  async joinRefund() {
    // --real-pace; lookups of 100, a key's share at most 60. A, two under its
    // share, asks once (the pace's next start 0.6 s off), then a person's
    // lookup and a background one at once: both wait. B's person's lookup of
    // the background one's item joins it and lifts it — B's claim. A's
    // person's lookup takes A's last call; the lifted one is refused at its
    // turn (A's share spent), Last.fm asked nothing of it: B asks as itself.
    const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
    const [a, b] = [await newNode(), await newNode()];
    const day0 = Math.floor(Date.now() / DAY);
    deskDb.prepare("INSERT INTO node_spend (lane, pubkey, started, n) VALUES ('lookup', ?, ?, 58)")
      .run(a.key.pubHex, day0 - 5);
    deskDb.prepare("INSERT INTO nodes (pubkey, born) VALUES (?, ?)").run(a.key.pubHex, Date.parse(a.cert.issued_at));
    await ask(a, "/v1/tag/info", { tag: "Warm" });
    const first = ask(a, "/v1/tag/info", { tag: "First" }, { person: true });
    await sleep(40);
    const second = ask(a, "/v1/artist/info", { artist: "Lifted" });
    await sleep(150);
    const joiner = ask(b, "/v1/artist/info", { artist: "Lifted" }, { person: true });
    const [one, two, three] = await Promise.all([first, second, joiner]);
    return { a: [one.status, two.status, two.body.error ?? null], b: [three.status, three.body.charged],
             claim: desk.obj.persons.get(b.key.pubHex).tokens, classes,
             calls: upstream.calls.map((c) => c.params.method) };
  },

  async blocker() {
    // --patch a small cache (--cache-cap). Day 0: a long tag, first into the
    // empty cache (its priority one key's for its bytes, the least there
    // will be), then asked by --sybils keys more the same day — hits, its
    // priority as it was; then eight short tags, one key's each, fill the
    // cache. Day 1: six new tags of the short ones' length, each asked by
    // three keys one after another.
    const sybils = Number(option("--sybils"));
    const day0 = Math.floor(runNow() / DAY);
    const on = (d) => { clock.offset = (day0 + d) * DAY + DAY / 2 - runNow(); };
    const [filler, attacker] = [await newNode(), await newNode()];
    const askers = [await newNode(), await newNode(), await newNode()];
    const held = () => tables().cache.map((r) => r.k.slice(r.k.indexOf(":") + 1));
    on(0);
    const long = `Blocker ${"x".repeat(200)}`;
    await ask(attacker, "/v1/tag/info", { tag: long });
    for (let i = 0; i < sybils; i++) await ask(await newNode(), "/v1/tag/info", { tag: long });
    for (let i = 0; i < 8; i++) await ask(filler, "/v1/tag/info", { tag: `Fill ${String(i).padStart(2, "0")}` });
    const longRow = () => tables().cache.find((r) => r.k.endsWith(long)) ?? null;
    const before = longRow();
    on(1);
    const per = [];
    for (let i = 0; i < 6; i++) {
      const name = `Newb ${String(i).padStart(2, "0")}`;
      const c0 = upstreamCount();
      for (const n of askers) await ask(n, "/v1/tag/info", { tag: name });
      per.push({ name, calls: upstreamCount() - c0, kept: held().includes(name) });
    }
    const counts = tables().cache_days.filter((r) => r.method === "tag.getInfo")
      .reduce((sum, r) => ({ evicted: sum.evicted + r.evicted, refused: sum.refused + r.refused }),
              { evicted: 0, refused: 0 });
    const after = longRow();
    return { per, counts, total: tables().cache.reduce((sum, r) => sum + r.bytes, 0),
             long: { bytes: before.bytes, hBefore: before.h, hAfter: after?.h ?? null,
                     popularity: desk.obj.popularity(`tag.getInfo|name:${long}`) },
             aging: Number(tables().desk_meta.find((r) => r.k === "aging")?.v ?? 0) };
  },

  async votes() {
    // --patch the sketch's write to a short while. Who votes: a key whose
    // share is spent asks an item (refused); a key born this week asks
    // another (answered); a key of before asks a third (answered), then ten
    // items more. What the votes wrote of the sketch, before its write's
    // while and after.
    const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
    const [spent, young, old] = [await newNode(), await newNode({ issuedAt: new Date(runNow() - 3_600_000) }),
                                 await newNode()];
    deskDb.prepare("INSERT INTO node_spend (lane, pubkey, started, n) VALUES ('lookup', ?, ?, 5000)")
      .run(spent.key.pubHex, Math.floor(Date.now() / DAY) - 1);
    deskDb.prepare("INSERT INTO nodes (pubkey, born) VALUES (?, ?)")
      .run(spent.key.pubHex, Date.parse(spent.cert.issued_at));
    const votes = (name) => Math.min(...desk.obj.cellsOf(`artist.getInfo|name:${name}`)
      .map((i) => desk.obj.sketchOf()[i]));
    desk.sql.trace = [];
    const writes = () => desk.sql.trace.filter(([q]) => /INSERT INTO sketch/.test(q)).map(([, p]) => p[0]);
    const refused = await ask(spent, "/v1/artist/info", { artist: "Refused Item" });
    const answered = await ask(young, "/v1/artist/info", { artist: "Young Item" });
    await ask(old, "/v1/artist/info", { artist: "Old Item" });
    for (let i = 0; i < 10; i++) await ask(old, "/v1/artist/info", { artist: `More ${i}` });
    const before = writes();
    await sleep(Number(option("--wait")));
    const after = writes();
    desk.sql.trace = null;
    // Admitted, then refused at its turn: a background lookup deep in the
    // persons' reserve, no lane to lend it a token, told to come back
    drain("history", "scrobble", "connect", "nowplaying");
    desk.obj.bucketOf("lookup", Date.now());
    desk.obj.buckets.get("lookup").tokens = 0;
    const waited = await ask(old, "/v1/artist/info", { artist: "Waited Item" });
    return { refusedStatus: refused.status, youngStatus: answered.status, waitedStatus: waited.status,
             waited: votes("Waited Item"),
             refused: votes("Refused Item"), young: votes("Young Item"), old: votes("Old Item"),
             writesBefore: before.length, writesAfter: after.length, blocksAfter: new Set(after).size,
             stored: tables().sketch.length };
  },

  async manyKeys() {
    // --real-pace (a short pace, --patch). One key keeps eight background
    // lookups waiting the whole time, each asked again when answered; six
    // keys keep one waiting each, three rounds: the order Last.fm is asked in.
    const nLights = Number(option("--lights"));
    const rounds = Number(option("--rounds"));
    const heavy = await newNode();
    const lights = [];
    for (let i = 0; i < nLights; i++) lights.push(await newNode());
    const before = upstreamCount();
    let stop = false;
    let n = 0;
    const heavyLoops = Array.from({ length: 8 }, async () => {
      while (!stop) await ask(heavy, "/v1/tag/info", { tag: `H ${n++}` });
    });
    await new Promise((done) => setTimeout(done, 50));
    const lightStatuses = await Promise.all(lights.map(async (node, i) => {
      const out = [];
      for (let k = 0; k < rounds; k++) out.push((await ask(node, "/v1/tag/info", { tag: `L${i} ${k}` })).status);
      return out;
    }));
    const order = upstream.calls.slice(before).map((c) => c.params.tag.split(" ")[0]);
    stop = true;
    await Promise.all(heavyLoops);
    return { order, lightStatuses };
  },

  async retry() {
    // Every other lane empty, so none lends; the clock where one token's
    // time at the lookups' even pace ends mid-minute. The lookups' bucket
    // two and a half minutes of refill short of a token over the persons'
    // reserve, then two hours short: ten background lookups each, one after
    // another, each told when to come back — with the instant it was asked
    // and one token's time at the pace.
    const node = await newNode();
    const even = desk.obj.paceOf("lookup", Date.now(), 0).even;
    const minute = 60_000;
    const end = Date.now() + 1 / even;
    clock.offset += Math.ceil(end / minute) * minute + minute / 2 - end - minute;
    drain("history", "scrobble", "connect", "nowplaying");
    const probe = async (shortMs, tag) => {
      const lookup = desk.obj.bucketOf("lookup", Date.now());
      desk.obj.buckets.get("lookup").tokens = lookup.capacity / 4 + 1 - lookup.rate * shortMs;
      const out = [];
      for (let i = 0; i < 10; i++) {
        const at = Date.now();
        const r = await ask(node, "/v1/artist/info", { artist: `${tag} ${i}` });
        out.push([r.status, r.body.error ?? null, r.body.retry_after ?? null, at]);
      }
      return out;
    };
    const shallow = await probe(150_000, "Shallow");
    const deep = await probe(2 * 3_600_000, "Deep");
    return { shallow, deep, tokenMs: 1 / desk.obj.paceOf("lookup", Date.now(), 0).even };
  },

  async release() {
    // A person's lookup is given its turn five seconds before a UTC
    // midnight, and Last.fm's 33 comes between its turn and its call, after
    // the midnight (written here as the turn is given): the turn goes back.
    const node = await newNode();
    const day = Math.floor(runNow() / DAY);
    clock.offset = (day + 1) * DAY - 5_000 - runNow();
    // The bucket half full, so its stored level is held to no capacity
    desk.obj.buckets.get("lookup") ?? desk.obj.bucketOf("lookup", Date.now());
    desk.obj.buckets.get("lookup").tokens = desk.obj.bucketOf("lookup", Date.now()).capacity / 2;
    const grant = desk.obj.grant;
    desk.obj.grant = function (pick, now) {
      grant.call(this, pick, now);
      clock.offset += 10_000;
      deskDb.prepare("INSERT INTO stops (kind, at, code) VALUES ('reads', ?, 33)").run(Date.now());
    };
    const r = await ask(node, "/v1/artist/info", { artist: "Given Back" }, { person: true });
    delete desk.obj.grant;
    // The stored level as a new instance would read it now (bucketOf)
    const stored = tables().buckets.find((b) => b.lane === "lookup");
    const now = Date.now();
    const readBack = Math.min(desk.obj.bucketOf("lookup", now).capacity,
                              stored.tokens + desk.obj.paceOf("lookup", now, 0).even * (now - (stored.hour + 1) * 3_600_000));
    return { answer: [r.status, r.body.error ?? null, r.body.charged], classes, day,
             days: tables().cache_days.map(({ day: d, misses }) => [d, misses]),
             calls: upstreamCount(), counted: tables().lane_calls.reduce((sum, c) => sum + c.n, 0),
             claim: desk.obj.persons.get(node.key.pubHex).tokens,
             tokens: desk.obj.bucketOf("lookup", now).tokens, readBack };
  },

  async privacy() {
    // Everything a person's node sends, then what the Worker kept and wrote.
    const node = await newNode();
    const session = await connect(node);
    const secretTitle = "A Song Nobody Must Know";
    await ask(node, "/v1/scrobble", { session, scrobbles: [{ artist: "Private Artist", track: secretTitle,
                                                             timestamp: nowS() - 120, album: "Private Album" }] });
    await ask(node, "/v1/nowplaying", { session, artist: "Private Artist", track: secretTitle });
    await ask(node, "/v1/history", { session });
    await ask(node, "/v1/artist/info", { artist: "Public Artist" });
    await desk.fire();
    const kept = JSON.stringify(tables());
    const needles = [session.sk, session.ticket, GOOD_TOKEN, USER, secretTitle, "Private Artist", "Private Album",
                     "Song 0", "203.0.113.9"];
    return { leakedInStore: needles.filter((n) => kept.includes(n)), consoleLines,
             connects: [tables().connect_networks.map((r) => r.n), tables().connect_days.map((r) => [r.ended, r.n])],
             nodeRow: tables().node_spend.map((r) => Object.keys(r).sort()),
             source: { consoleCalls: (readFileSync(join(workerDir, "lastfm.js"), "utf-8").match(/console\./g) || []).length } };
  },
};

// ---------------------------------------------------------------------------

if (serveMode) {
  const { createServer } = await import("node:http");
  const server = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = Buffer.concat(chunks);
    const reply = (status, obj) => { res.writeHead(status, { "Content-Type": "application/json" }); res.end(JSON.stringify(obj)); };
    try {
      if (req.url === "/__harness/certify") {
        const { pubkey, issued_at } = JSON.parse(body);
        return reply(200, await certify(pubkey, issued_at ? { issuedAt: new Date(issued_at) } : {}));
      }
      if (req.url === "/__harness/upstream") return reply(200, upstream.calls);
      if (req.url === "/__harness/next") { upstream.next.push(...JSON.parse(body)); return reply(200, {}); }
      if (req.url === "/__harness/down") { upstream.down = JSON.parse(body).down; return reply(200, {}); }
      if (req.url === "/__harness/vars") {
        for (const [k, v] of Object.entries(JSON.parse(body))) { if (v === null) delete env[k]; else env[k] = v; }
        return reply(200, {});
      }
      if (req.url === "/__harness/clock") { clock.offset += JSON.parse(body).ms; return reply(200, {}); }
      if (req.url === "/__harness/tables") return reply(200, tables());
      if (req.url === "/__harness/classes") return reply(200, classes);
      if (req.url === "/__harness/token") return reply(200, { token: GOOD_TOKEN, user: USER });
      const response = await worker.fetch(new Request(`https://lastfm.test${req.url}`, {
        method: req.method, headers: { "Content-Type": req.headers["content-type"] || "application/json",
                                       "CF-Connecting-IP": "203.0.113.9",
                                       ...(req.headers["x-sautium-ask"] !== undefined
                                         ? { "X-Sautium-Ask": req.headers["x-sautium-ask"] } : {}) },
        body: body.length ? body : undefined,
      }), env);
      res.writeHead(response.status, Object.fromEntries(response.headers));
      res.end(Buffer.from(await response.arrayBuffer()));
    } catch (e) {
      reply(500, { error: String(e) });
    }
  });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  print({ url: `http://127.0.0.1:${server.address().port}`, authority_pub: authority.pubHex });
  await new Promise(() => {});        // serves until the test ends the process
} else {
  if (!scenarios[scenarioName]) throw new Error(`unknown scenario ${scenarioName}`);
  // Printed, then gone: a timer the desk armed (its sketch's write) holds no
  // run open
  process.stdout.write(`${JSON.stringify(await played(scenarios[scenarioName]()))}\n`, () => process.exit(0));
}
