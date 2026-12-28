// Drives the REAL worker/mirror.js in Node (DB-MIRROR-1): R2 in memory, held to
// the rules Cloudflare's documents state; MetaBrainz's server faked at `fetch`;
// and the Workflow's engine, which keeps each step's result, tries a failed one
// again and may lose the machine at any step — no request leaves the process.
//
//   node mirror_worker_harness.mjs --scenario <name>
//   node mirror_worker_harness.mjs --serve <folder>
//
// A scenario prints one JSON object of what it saw. --serve answers HTTP on
// 127.0.0.1 for the node's own client (tests/p2p/test_mirror_worker.py),
// MetaBrainz's server being <folder>, laid out as its fullexport: the first
// line is {url}; POST /__harness/copy runs a copy to its end and answers what
// became of it, POST /__harness/state sets {fails, drops}: a status in place
// of every answer, the bytes of an archive after which its line breaks.

import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { createHash, randomBytes } from "node:crypto";

const args = process.argv.slice(2);
const scenarioName = args[args.indexOf("--scenario") + 1];
const serveFolder = args.includes("--serve") ? args[args.indexOf("--serve") + 1] : null;
const here = dirname(fileURLToPath(import.meta.url));
const PART = 1024;                              // of the 64 MiB
const MIN_PART = 512;                           // of R2's 5 MiB
const DAY = 86_400_000;

let src = readFileSync(resolve(here, "../../worker/mirror.js"), "utf-8");
function patch(line, replacement) {
  if (!src.includes(line)) throw new Error(`pattern not found: ${line}`);
  src = src.replace(line, replacement);
}
patch('import { WorkflowEntrypoint } from "cloudflare:workers";',
      "class WorkflowEntrypoint { constructor(ctx, env) { this.env = env; } }");
patch('import { NonRetryableError } from "cloudflare:workflows";',
      "class NonRetryableError extends Error { nonRetryable = true; }");
patch("const PART = 64 * 1024 * 1024;", `const PART = ${PART};`);
patch("new Uint8Array(1024 * BLOCK)", "new Uint8Array(4 * BLOCK)");     // as a real part, more than is held at once
const tmp = mkdtempSync(join(tmpdir(), "sautium-mirror-"));
writeFileSync(join(tmp, "mirror.mjs"), src);
const { default: worker, MirrorCopy } = await import(pathToFileURL(join(tmp, "mirror.mjs")).href);
rmSync(tmp, { recursive: true, force: true });

const sha = (bytes) => createHash("sha256").update(bytes).digest("hex");
const clock = { offset: 0 };
const machineNow = Date.now.bind(Date);
Date.now = () => machineNow() + clock.offset;

// ---------------------------------------------------------------------------
// R2
// ---------------------------------------------------------------------------

async function bytesOf(value) {
  if (typeof value === "string") return Buffer.from(value);
  if (value instanceof ReadableStream) {
    // Cloudflare refuses a stream whose length it does not know: the body of an answer with a Content-Length
    if (!value.knownLength) throw new TypeError("Provided readable stream must have a known length");
    const bytes = Buffer.from(await new Response(value).arrayBuffer());
    if (bytes.length !== value.knownLength) throw new Error("the stream ended early");
    return bytes;
  }
  throw new TypeError("not a value R2 takes");
}

function uneven(bytes) {
  // As a network gives them: no chunk owes anything to a block of a hash
  let at = 0, n = 0;
  return new ReadableStream({ pull(controller) {
    if (at === bytes.length) return controller.close();
    const chunk = bytes.subarray(at, at + [1, 63, 64, 200, 0, 700][n++ % 6]);
    at += chunk.length;
    controller.enqueue(new Uint8Array(chunk));
  } });
}

function newBucket() {
  const objects = new Map(), uploads = new Map(), counts = { get: 0, put: 0, most: 0 };
  const ended = new Set();
  let serial = 0;
  const seen = (key) => {
    const { bytes, etag, uploaded } = objects.get(key);
    return { key, size: bytes.length, etag, httpEtag: `"${etag}"`, uploaded };
  };
  const store = (key, bytes) => {
    objects.set(key, { bytes, etag: `${sha(bytes).slice(0, 16)}-${++serial}`, uploaded: new Date(Date.now()) });
    return seen(key);
  };
  const upload = (key, uploadId) => ({
    key, uploadId,
    async uploadPart(partNumber, value) {
      const bytes = await bytesOf(value), parts = uploads.get(uploadId);
      if (!parts) throw new Error("NoSuchUpload");
      parts.set(partNumber, { bytes, etag: sha(bytes) });
      return { partNumber, etag: sha(bytes) };
    },
    async abort() {
      if (!uploads.delete(uploadId) && !ended.has(uploadId)) throw new Error("NoSuchUpload");
      ended.add(uploadId);
    },
    async complete(parts) {
      const kept = uploads.get(uploadId);
      if (!kept) throw new Error("NoSuchUpload");
      parts.forEach(({ partNumber, etag }, i) => {
        const part = kept.get(partNumber), last = i === parts.length - 1;
        if (partNumber !== i + 1 || part?.etag !== etag) throw new Error("InvalidPart");
        if (!last && (part.bytes.length < MIN_PART || part.bytes.length !== kept.get(1).bytes.length)) throw new Error("InvalidPartSize");
      });
      uploads.delete(uploadId);
      ended.add(uploadId);
      return store(key, Buffer.concat(parts.map(({ partNumber }) => kept.get(partNumber).bytes)));
    },
  });
  return {
    objects, uploads, counts,
    async head(key) { return objects.has(key) ? seen(key) : null; },
    async get(key, { range } = {}) {
      counts.get += 1;
      if (!objects.has(key)) return null;
      const { bytes } = objects.get(key);
      const slice = range ? bytes.subarray(range.offset, range.offset + range.length) : bytes;
      counts.most = Math.max(counts.most, slice.length);
      return { ...seen(key), body: uneven(slice), json: async () => JSON.parse(bytes.toString()),
               text: async () => bytes.toString() };
    },
    async put(key, value, { onlyIf } = {}) {
      const bytes = await bytesOf(value);
      const there = objects.get(key)?.etag;
      if (onlyIf?.etagMatches && there !== onlyIf.etagMatches) return null;
      if (onlyIf?.etagDoesNotMatch === "*" && there) return null;
      counts.put += 1;
      return store(key, bytes);
    },
    async delete(keys) { for (const key of [keys].flat()) objects.delete(key); },
    async list({ prefix, cursor }) {        // two at a time: whoever lists reads on
      const keys = [...objects.keys()].filter((k) => k.startsWith(prefix)).sort();
      const page = keys.filter((k) => !cursor || k > cursor).slice(0, 2);
      const truncated = page.length > 0 && page.at(-1) !== keys.at(-1);
      return { objects: page.map(seen), truncated, ...(truncated ? { cursor: page.at(-1) } : {}) };
    },
    async createMultipartUpload(key) {
      const uploadId = `upload-${++serial}`;
      uploads.set(uploadId, new Map());
      return upload(key, uploadId);
    },
    resumeMultipartUpload: upload,
  };
}

// ---------------------------------------------------------------------------
// MetaBrainz's server
// ---------------------------------------------------------------------------

// `files` by path; `fail(path, n, range)`: a status, "drop", "whole" or "short" for the n-th request of that range of a path
const source = { files: new Map(), seen: [], open: 0, fail: () => null };
const SOURCE = "https://data.metabrainz.org/pub/musicbrainz/data/fullexport/";

function publish(version, core = randomBytes(PART * 3 + 100), derived = randomBytes(PART * 2)) {
  const sums = `${sha(derived)} *mbdump-derived.tar.bz2\n${sha(randomBytes(9))} *mbdump-edit.tar.bz2\n${sha(core)} *mbdump.tar.bz2\n`;
  source.files.set("LATEST", Buffer.from(`${version}\n`));
  for (const [name, bytes] of Object.entries({ "SHA256SUMS": Buffer.from(sums), "SHA256SUMS.asc": Buffer.from(`signed ${version}`),
                                               "mbdump.tar.bz2": core, "mbdump-derived.tar.bz2": derived })) {
    source.files.set(`${version}/${name}`, bytes);
  }
}

const read = (path) => source.files.get(path)
  ?? (serveFolder && existsSync(join(serveFolder, path)) ? readFileSync(join(serveFolder, path)) : null);

globalThis.fetch = async (url, { headers = {}, method = "GET", cache } = {}) => {
  if (!url.startsWith(SOURCE)) throw new Error(`a request to ${url}`);
  if (cache !== "no-store" || !headers["User-Agent"]) throw new Error("asked as no guest does");
  if (source.open) throw new Error("a second connection beside one that reads");
  const path = url.slice(SOURCE.length), range = headers.Range?.match(/^bytes=(\d+)-(\d+)$/)?.slice(1).map(Number);
  const nth = source.seen.filter((s) => s.path === path && s.range === headers.Range).length + 1;
  source.seen.push({ path, range: headers.Range, method });
  const fails = source.fail(path, nth, range), bytes = read(path);
  if (fails === "drop" && !range) throw new TypeError("network error");
  if (typeof fails === "number") return new Response(null, { status: fails });
  if (!bytes) return new Response("<html>", { status: 404 });
  const whole = !range || fails === "whole";
  if (fails === "short" && range[1] > range[0]) range[1] = range[0] + Math.floor((range[1] - range[0]) / 2);
  const slice = whole ? bytes : bytes.subarray(range[0], range[1] + 1);
  source.open += 1;
  const over = () => { source.open -= 1; };
  const body = new ReadableStream({
    async pull(controller) {
      await new Promise((r) => setImmediate(r));
      controller.enqueue(new Uint8Array(fails === "drop" ? slice.subarray(0, 10) : slice));
      over();
      if (fails === "drop") controller.error(new TypeError("network error"));
      else controller.close();
    },
    cancel: over,
  }, { highWaterMark: 0 });
  body.knownLength = slice.length;
  const answer = new Response(body, { status: whole ? 200 : 206, headers: {
    "Content-Length": String(slice.length), ...(whole ? {} : { "Content-Range": `bytes ${range[0]}-${range[1]}/${bytes.length}` }) } });
  Object.defineProperty(answer, "body", { value: body });
  return answer;
};

// ---------------------------------------------------------------------------
// The Workflow's engine
// ---------------------------------------------------------------------------

let instances = 0;
// One instance to its end. `lost(name, when)`: whether the machine goes at this
// step, "before" its body ran or "after", its result not kept yet; the run then
// begins anew on the results kept. `after(name)`: called as each step ends.
async function runs(env, { lost = () => false, after = () => {}, slept = () => {}, id = `run-${++instances}` } = {}) {
  const kept = new Map(), waits = [], order = [];
  let restarts = 0;
  for (;;) {
    let gone;
    const machine = new Promise((r) => { gone = r; });
    const names = new Set();
    const lose = (name, when) => {
      if (!lost(name, when)) return null;
      gone("lost");
      return new Promise(() => {});             // the code of a machine that went goes no further
    };
    const named = (name) => {
      if (names.has(name)) throw new Error(`two steps are named ${name}`);
      names.add(name);
    };
    const step = {
      async do(name, { retries }, body) {
        named(name);
        if (kept.has(name)) return structuredClone(kept.get(name));
        for (let n = 1; ; n++) {
          await lose(name, "before");
          try {
            const result = await body();
            if (JSON.stringify(result ?? null).length > 1 << 20) throw new Error("a result over 1 MiB");
            await lose(name, "after");
            kept.set(name, structuredClone(result ?? null));
            order.push(name);
            await after(name);
            return kept.get(name);
          } catch (e) {
            if (e.nonRetryable || n > retries.limit) throw e;
            waits.push(name);
          }
        }
      },
      async sleep(name, duration) {
        named(name);
        if (kept.has(name)) return;
        await slept(name, duration);
        if (duration === "1 day") clock.offset += DAY;
        else if (duration !== "10 seconds") throw new Error(duration);
        kept.set(name, null);
      },
    };
    const instance = new MirrorCopy({}, env);
    const end = await Promise.race([machine, instance.run({ instanceId: id }, step).then(() => "done", (e) => e)]);
    if (end !== "lost") return { id, steps: order, waits, restarts, error: end === "done" ? null : end.message };
    restarts += 1;
    source.open = 0;
  }
}

const newEnv = () => ({ MIRROR: newBucket(), BRAKE_ADDRESS: { asked: [], async limit({ key }) {
  this.asked.push(key);
  return { success: this.asked.filter((k) => k === key).length <= (this.most ?? Infinity) };
} } });
const get = (env, path, headers = {}, method = "GET") =>
  worker.fetch(new Request(`https://mirror.test${path}`, { method, headers }), env);
const pointed = (env) => {
  const object = env.MIRROR.objects.get("musicbrainz/current.json");
  return object ? JSON.parse(object.bytes.toString()) : null;
};
// What is offered is MetaBrainz's, whole: whatever the pointer names lies there with the sum its version's sums say
const published = new Map();
function truth(env) {
  const held = pointed(env);
  for (const v of [held, held?.previous].filter(Boolean)) {
    const at = (name) => env.MIRROR.objects.get(v.folder + name)?.bytes;
    if (!published.has(v.version)) published.set(v.version, source.files.get(`${v.version}/SHA256SUMS`).toString());
    if (at("SHA256SUMS")?.toString() !== published.get(v.version)) throw new Error(`${v.version}: other sums`);
    for (const line of published.get(v.version).trim().split("\n")) {
      const [sum, name] = line.split(" *");
      if (name !== "mbdump-edit.tar.bz2" && (!at(name) || sha(at(name)) !== sum)) {
        throw new Error(`the pointer names ${v.version}/${name}, which is not MetaBrainz's`);
      }
    }
  }
}
const keys = (env) => [...env.MIRROR.objects.keys()].sort();
const folders = (env) => [...new Set(keys(env).filter((k) => !k.endsWith(".json")).map((k) => k.split("/").slice(1, 3).join("/")))];
const [V1, V2, V3] = ["20261212-002230", "20261219-002220", "20261226-002605"];
function afresh() {
  source.files.clear();
  published.clear();
  source.seen.length = 0;
  source.fail = () => null;
}

const scenarios = {
  async copy() {
    const env = newEnv();
    publish(V1);
    const before = (await get(env, "/musicbrainz/LATEST")).status;
    const offered = [];
    const run = await runs(env, { after: async () => {
      truth(env);
      offered.push((await get(env, "/musicbrainz/LATEST")).status);
    } });
    const mostRead = env.MIRROR.counts.most;
    const latest = await (await get(env, "/musicbrainz/LATEST")).text();
    return { before, mostRead, part: PART, latest, run, offered, keys: keys(env), asked: source.seen, uploads: env.MIRROR.uploads.size,
             sizes: Object.fromEntries(Object.entries(pointed(env).files).map(([n, f]) => [n, f.size])),
             core: source.files.get(`${V1}/mbdump.tar.bz2`).length };
  },

  async every_tail() {
    // An archive that ends anywhere in a block of the hash, at a part's end and before the first one's
    const seen = {};
    for (const size of [1, 55, 56, 63, 64, 65, 119, 120, PART - 1, PART, PART + 1, 2 * PART + 55, 2 * PART + 56, 2 * PART + 64]) {
      afresh();
      publish(V1, randomBytes(size));
      const env = newEnv(), run = await runs(env, { after: () => truth(env) });
      seen[size] = [run.error, pointed(env)?.files["mbdump.tar.bz2"].size];
    }
    return seen;
  },

  async read_back_short() {
    // R2's answer ends before the range does: the part is read again, and the sum is right
    const env = newEnv(), { get: whole } = env.MIRROR;
    publish(V1);
    let short = 0;
    env.MIRROR.get = async (key, options) => {
      const object = await whole(key, options);
      if (!options?.range || short++ % 2) return object;
      return whole(key, { range: { ...options.range, length: options.range.length - 64 } });
    };
    const run = await runs(env, { after: () => truth(env) });
    return { error: run.error, waits: run.waits, version: pointed(env)?.version };
  },

  async interrupted() {
    // The machine lost before and after each step's body, over a version already offered
    publish(V1);
    const base = newEnv();
    await runs(base);
    publish(V2);
    const names = (await runs(newEnv())).steps;
    const seen = {};
    for (const name of names) {
      for (const when of ["before", "after"]) {
        const env = newEnv();
        for (const [k, v] of base.MIRROR.objects) env.MIRROR.objects.set(k, { ...v, uploaded: new Date(Date.now()) });
        let once = false;
        const run = await runs(env, { after: () => truth(env), lost: (n, w) => {
          truth(env);
          if (once || n !== name || w !== when) return false;
          return (once = true);
        } });
        truth(env);
        seen[`${name}, ${when}`] = { restarts: run.restarts, error: run.error, version: pointed(env)?.version,
                                     previous: pointed(env)?.previous, folders: folders(env), id: run.id };
      }
    }
    return { names, seen };
  },

  async every_ask_fails() {
    // Each kind of failure at each file's first two asks: the copy waits and goes on. Of LATEST's a 404 too
    const seen = {};
    for (const how of [503, "drop", "whole", "short", 404]) {
      afresh();
      publish(V1);
      source.fail = (path, nth, range) => (nth <= 2 && (how === 404 ? path === "LATEST" : range || !["whole", "short"].includes(how)) ? how : null);
      const env = newEnv();
      const run = await runs(env, { after: () => truth(env) });
      seen[how] = { error: run.error, waits: run.waits.length, version: pointed(env)?.version };
    }
    return seen;
  },

  async not_metabrainzs() {
    // What is copied is not what the sums say, or leaves in the middle: V1 stays, nothing of V2 does, and the next week's copy is made
    const seen = {};
    const other = (path) => source.files.set(path, randomBytes(source.files.get(path).length));
    for (const [what, wrong] of Object.entries({
      "other core": () => other(`${V2}/mbdump.tar.bz2`),
      "other derived": () => other(`${V2}/mbdump-derived.tar.bz2`),
      "no sum": () => source.files.set(`${V2}/SHA256SUMS`, Buffer.from("not a line\n")),
      "no signature": () => source.files.delete(`${V2}/SHA256SUMS.asc`),
      "gone in the middle": () => { source.fail = (path, nth, range) => (path.startsWith(V2) && range?.[0] >= PART ? 404 : null); },
      "down for good": () => { source.fail = (path) => (path.startsWith(V2) ? 503 : null); },
    })) {
      afresh();
      const env = newEnv();
      publish(V1);
      await runs(env);
      publish(V2);
      wrong();
      const run = await runs(env, { after: () => truth(env) });
      const held = pointed(env), left = folders(env), uploads = env.MIRROR.uploads.size;
      const served = (await get(env, `/musicbrainz/${V1}/mbdump.tar.bz2`)).status;
      source.fail = () => null;
      publish(V3);
      await runs(env);
      truth(env);
      seen[what] = { error: run.error, tries: run.waits.length, version: held.version, folders: left, uploads, served,
                     next: pointed(env).version };
    }
    return seen;
  },

  async a_week_later() {
    const env = newEnv();
    publish(V1);
    await runs(env);
    const asked = source.seen.length;
    const again = await runs(env);
    const askedAgain = source.seen.slice(asked).map((s) => s.path);
    publish(V2);
    const at = async (v) => (await get(env, `/musicbrainz/${v}/mbdump.tar.bz2`, { Range: "bytes=5-" })).status;
    let meanwhile;
    const run = await runs(env, { after: () => truth(env), slept: async (name, duration) => {
      if (duration === "1 day") meanwhile = [await at(V1), await at(V2)];
    } });
    const after = [await at(V1), await at(V2)];
    source.files.set("LATEST", Buffer.from(V1));            // MetaBrainz withdrew one
    const back = await runs(env);
    return { again: again.steps, askedAgain, error: run.error, meanwhile, after, back: back.steps,
             folders: folders(env), id: run.id, previous: pointed(env).previous };
  },

  async two_at_once() {
    // A copy begun by hand beside the week's: of the same version, and of a newer one, each at its worst moment
    const seen = {};
    for (const [what, newer] of [["the same", V2], ["a newer", V3]]) {
      for (const moment of ["mbdump.tar.bz2: check", "the pointer moves"]) {
        afresh();
        const env = newEnv();
        publish(V1);
        await runs(env);
        publish(V2);
        let other;
        const run = await runs(env, { after: async (name) => {
          truth(env);
          if (other || name !== moment) return;
          if (newer !== V2) publish(newer);
          other = await runs(env, { after: () => truth(env) });
        } });
        truth(env);
        seen[`${what}, at ${moment}`] = { errors: [run.error, other.error], version: pointed(env).version,
                                          previous: pointed(env).previous, folders: folders(env), ids: [run.id, other.id] };
      }
    }
    return seen;
  },

  async raced() {
    // Another copy moves the pointer between this one's reading of it and its writing: the first pointer there is, and
    // each of the two writes of a later copy
    const seen = {};
    for (const at of ["first", 1, 2]) {
      afresh();
      const env = newEnv(), { put } = env.MIRROR;
      if (at !== "first") {
        publish(V1);
        await runs(env);
      }
      publish(V2);
      let writes = 0, other;
      env.MIRROR.put = async (key, value, options) => {
        if (key.endsWith("current.json") && ++writes === (at === "first" ? 1 : at)) {
          env.MIRROR.put = put;
          publish(V3);
          other = await runs(env, { after: () => truth(env) });
        }
        return put(key, value, options);
      };
      const run = await runs(env, { after: () => truth(env) });
      truth(env);
      seen[at] = { errors: [run.error, other.error], waits: run.waits, version: pointed(env).version,
                   previous: pointed(env).previous, folders: folders(env), other: other.id };
    }
    return seen;
  },

  async left_behind() {
    // A run ended by hand leaves its archives: the next one takes them, never those of one under way
    const env = newEnv();
    publish(V1);
    await env.MIRROR.put(`musicbrainz/${V1}/ended/mbdump.tar.bz2`, "x");
    clock.offset += 5 * DAY;
    await env.MIRROR.put(`musicbrainz/${V1}/running/mbdump.tar.bz2`, "x");
    clock.offset += DAY;
    const run = await runs(env);
    return { error: run.error, id: run.id, folders: folders(env) };
  },

  async swept_from_under() {
    // A run so slow that another's sweep took its first archive: it does not offer what is gone
    const env = newEnv();
    publish(V1);
    await runs(env);
    publish(V2);
    const run = await runs(env, { after: (name) => {
      truth(env);
      if (name === "SHA256SUMS.asc: kept") env.MIRROR.objects.delete(keys(env).find((k) => k.includes(V2) && k.includes("derived")));
    } });
    truth(env);
    return { error: run.error, version: pointed(env).version };
  },

  async served() {
    const env = newEnv();
    publish(V1);
    await runs(env);
    const core = source.files.get(`${V1}/mbdump.tar.bz2`), path = `/musicbrainz/${V1}/mbdump.tar.bz2`;
    const etag = (await get(env, path)).headers.get("ETag");
    const said = async (r) => ({ status: r.status, length: r.headers.get("Content-Length"), range: r.headers.get("Content-Range"),
                                 bytes: Buffer.from(await r.arrayBuffer()) });
    const ranged = {};
    for (const range of [null, "bytes=0-", "bytes=100-", "bytes=100-199", "bytes=0-0", "bytes=-100", `bytes=-${core.length * 2}`,
                         `bytes=${core.length - 1}-`, `bytes=3000-${core.length * 2}`, `bytes=${core.length}-`, "bytes=-0", "bytes=-",
                         "bytes=200-100", "bytes=0-1,5-6", "items=0-5", "bytes=x-"]) {
      const { bytes, ...r } = await said(await get(env, path, range ? { Range: range } : {}));
      const from = r.range?.match(/^bytes (\d+)-(\d+)\//)?.slice(1).map(Number) ?? [0, core.length - 1];
      ranged[range] = { ...r, right: r.status === 416 ? bytes.length === 0 : bytes.equals(core.subarray(from[0], from[1] + 1)) };
    }
    const under = async (ifRange) => (await get(env, path, { Range: "bytes=100-", "If-Range": ifRange })).status;
    const gets = env.MIRROR.counts.get;
    const nothing = {};
    for (const p of ["/", "/musicbrainz", "/musicbrainz/", "/musicbrainz/current.json", "/musicbrainz/latest", `/musicbrainz/${V1}`,
                     `/musicbrainz/${V1}/`, `/musicbrainz/${V1}/mbdump-edit.tar.bz2`, `/musicbrainz/${V1}/run-1/mbdump.tar.bz2`,
                     `/musicbrainz/${V1}/LATEST`, `/musicbrainz/${V1}/constructor`, `/musicbrainz/${V1}/%2e%2e/current.json`,
                     "/musicbrainz/SHA256SUMS", "/robots.txt"]) nothing[p] = (await get(env, p)).status;
    const readsForNothing = env.MIRROR.counts.get - gets;
    const head = await get(env, path, { Range: "bytes=5-" }, "HEAD");
    const links = {};
    for (const n of ["mbdump.tar.bz2", "mbdump-derived.tar.bz2", "SHA256SUMS"]) {
      links[n] = (await get(env, `/musicbrainz/${V1}/${n}`)).headers.get("Link");
    }
    const methods = {};
    for (const m of ["POST", "PUT", "DELETE", "OPTIONS"]) methods[m] = (await get(env, path, {}, m)).status;
    const whole = await get(env, path);
    return { ranged, size: core.length, ifRange: [await under(etag), await under('"another"'), await under(`W/${etag}`)],
             nothing, readsForNothing, methods, links, otherVersion: (await get(env, `/musicbrainz/${V2}/mbdump.tar.bz2`)).status,
             head: { status: head.status, length: head.headers.get("Content-Length"), body: (await head.arrayBuffer()).byteLength },
             notice: await (await get(env, "/musicbrainz/NOTICE")).text(),
             type: whole.headers.get("Content-Type"), ranges: whole.headers.get("Accept-Ranges") };
  },

  async brake() {
    const env = newEnv();
    publish(V1);
    await runs(env);
    env.BRAKE_ADDRESS.most = 2;
    const at = (ip) => get(env, "/musicbrainz/LATEST", { "CF-Connecting-IP": ip });
    const one = [], home = [];
    const gets = env.MIRROR.counts.get;
    for (let i = 0; i < 4; i++) one.push((await at("203.0.113.7")).status);
    const reads = env.MIRROR.counts.get - gets;
    for (let i = 0; i < 4; i++) home.push((await at(`2001:db8:1:${i}::${i}`)).status);
    const refusal = await at("203.0.113.7");
    return { one, reads, home, neighbour: (await at("203.0.113.8")).status, after: refusal.headers.get("Retry-After") };
  },
};

if (serveFolder) {
  const env = newEnv(), state = { fails: null, drops: null };
  const server = createServer(async (req, res) => {
    let body = "";
    for await (const chunk of req) body += chunk;
    const json = (value) => { res.setHeader("Content-Type", "application/json"); res.end(JSON.stringify(value)); };
    if (req.url === "/__harness/copy") return json(await runs(env));
    if (req.url === "/__harness/state") return json(Object.assign(state, JSON.parse(body)));
    if (state.fails) { res.statusCode = state.fails; return res.end(); }
    const answer = await worker.fetch(new Request(`http://mirror.test${req.url}`, { method: req.method, headers: req.headers }), env);
    res.writeHead(answer.status, Object.fromEntries(answer.headers));
    const bytes = Buffer.from(await answer.arrayBuffer());
    if (state.drops === null || !req.url.endsWith("mbdump.tar.bz2")) return res.end(bytes);
    res.write(bytes.subarray(0, state.drops), () => { state.fails = 503; res.destroy(); });
  });
  server.listen(0, "127.0.0.1", () => console.log(JSON.stringify({ url: `http://127.0.0.1:${server.address().port}/musicbrainz` })));
} else {
  console.log(JSON.stringify(await scenarios[scenarioName]()));
}
