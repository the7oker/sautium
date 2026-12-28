/**
 * Cloudflare Worker — the project's mirror of the MusicBrainz dump
 * (DB-MIRROR-1). The two archives a node loads (backend/mb_dump_load.py), as
 * MetaBrainz publishes them, byte for byte, for every node that wants the
 * catalogue: MetaBrainz's own server gives a connection 0.4 to 1.9 MB/s, and a
 * thousand new nodes would be 8.4 TB of it.
 *
 * MirrorCopy, a Workflow on a weekly schedule, copies the newest version into
 * R2 over one connection at a time, checks what lies there against
 * MetaBrainz's SHA256SUMS, and only then moves the pointer to it. The fetch
 * handler serves what the pointer names and nothing else. A node believes none
 * of it: it checks MetaBrainz's signature of the sums itself
 * (backend/metabrainz_key.py), so what is wrong here costs time, never truth.
 *
 *   GET /musicbrainz/LATEST                    the version offered
 *   GET /musicbrainz/<version>/<file>          the archives, by Range too; SHA256SUMS, SHA256SUMS.asc
 *   GET /musicbrainz/NOTICE                    whose data it is and on what terms
 *
 * Nothing here records who asked for what (mirror.toml: no logs, no traces).
 */

import { WorkflowEntrypoint } from "cloudflare:workers";
import { NonRetryableError } from "cloudflare:workflows";

const SOURCE = "https://data.metabrainz.org/pub/musicbrainz/data/fullexport";
const HEADERS = { "User-Agent": "Sautium-mirror/1.0 ( https://sautium.net )", "Accept-Encoding": "identity" };
const ARCHIVES = ["mbdump-derived.tar.bz2", "mbdump.tar.bz2"];
const SUMS = ["SHA256SUMS", "SHA256SUMS.asc"];
const VERSION = /^\d{8}-\d{6}$/;

const ROOT = "musicbrainz/";
// {version, folder, files: {name: {size, etag}}, previous}: the one object that says what is
// offered. A copy writes into a folder of its own, so nothing the pointer names is ever written over
const POINTER = `${ROOT}current.json`;

// What a failed step fetches again, at most; at 0.4 MB/s it is three minutes. Whole blocks of SHA-256
const PART = 64 * 1024 * 1024;
// Between two parts: the server is everybody's, and this copy has days
const REST = "10 seconds";
// The version before is read to its end by whoever began it
const KEPT = "1 day";
// Older than any copy under way: what one left that was ended by hand
const LEFT_BEHIND_MS = 3 * 24 * 3600 * 1000;
// Tries over about three days, as long as a version is sure to lie there
const PATIENCE = { retries: { limit: 12, delay: "1 minute", backoff: "exponential" }, timeout: "30 minutes" };

const NOTICE = `The MusicBrainz database dump, as the MetaBrainz Foundation publishes it.

An unmodified copy, given free of charge by the Sautium project (https://sautium.net),
which is not connected with MetaBrainz or endorsed by it. The original, with all of its
files: ${SOURCE}/

mbdump.tar.bz2          core data: CC0 1.0
                        https://creativecommons.org/publicdomain/zero/1.0/
mbdump-derived.tar.bz2  annotations, ratings, tags: CC BY-NC-SA 3.0
                        https://creativecommons.org/licenses/by-nc-sa/3.0/us/

Each archive holds its licence in full as COPYING. SHA256SUMS.asc is MetaBrainz's own
signature: https://musicbrainz.org/doc/MusicBrainz_Database/Download says how to check it.
`;
const LICENCES = {
  "mbdump.tar.bz2": "https://creativecommons.org/publicdomain/zero/1.0/",
  "mbdump-derived.tar.bz2": "https://creativecommons.org/licenses/by-nc-sa/3.0/us/",
};

// ---------------------------------------------------------------------------
// The copy
// ---------------------------------------------------------------------------

export class MirrorCopy extends WorkflowEntrypoint {
  async run(event, step) {
    // Each step's result is kept: what ends this run, a deploy or a machine of
    // Cloudflare's, has it go on at the step under way.
    const bucket = this.env.MIRROR;
    const version = await step.do("the newest version", PATIENCE, async () => {
      const newest = (await (await ask("LATEST")).text()).trim();
      if (!VERSION.test(newest)) throw new Error(`LATEST names no version: ${newest.slice(0, 40)}`);
      const { held } = await pointer(bucket);
      return held && held.version >= newest ? null : newest;
    });
    if (!version) return;

    const folder = `${ROOT}${version}/${event.instanceId}/`;
    const files = {}, open = new Map();
    try {
      const sums = await step.do("the checksums", PATIENCE, async () => {
        const texts = {};
        for (const name of SUMS) texts[name] = await (await ask(`${version}/${name}`)).text();
        return texts;
      });
      const expected = Object.fromEntries(ARCHIVES.map((name) => [name, sumOf(sums.SHA256SUMS, name)]));
      for (const name of ARCHIVES) files[name] = await copied(step, bucket, version, folder, name, expected[name], open);
      for (const name of SUMS) {
        files[name] = await step.do(`${name}: kept`, PATIENCE, async () => described(await bucket.put(folder + name, sums[name])));
      }
    } catch (e) {
      await step.do("what was copied is removed", PATIENCE, async () => {
        // An unfinished upload is paid for as an object is, for seven days
        for (const [key, uploadId] of open) await bucket.resumeMultipartUpload(key, uploadId).abort();
        await removed(bucket, (key) => key.startsWith(folder));
      });
      throw e;
    }

    const before = await step.do("the pointer moves", PATIENCE, async () => {
      const { held, etag } = await pointer(bucket);
      if (held?.folder === folder) return held.previous?.folder ?? null;    // this step's last try moved it
      if (held && held.version >= version) return folder;                   // another copy was first: ours goes
      for (const [name, { etag }] of Object.entries(files)) {
        // A run of many days, and another's sweep meanwhile (LEFT_BEHIND_MS)
        if ((await bucket.head(folder + name))?.httpEtag !== etag) throw new NonRetryableError(`${folder}${name} is there no more`);
      }
      const { previous, ...was } = held ?? {};
      const moved = await bucket.put(POINTER, JSON.stringify({ version, folder, files, previous: held ? was : null }),
                                     { onlyIf: held ? { etagMatches: etag } : { etagDoesNotMatch: "*" } });
      if (!moved) throw new Error("another copy moved the pointer meanwhile");
      return held?.folder ?? null;
    });

    await step.sleep("a download under way still reads the version before", KEPT);
    await step.do("the version before is removed", PATIENCE, async () => {
      const { held, etag } = await pointer(bucket);
      if (held.folder === folder && held.previous) {
        const moved = await bucket.put(POINTER, JSON.stringify({ ...held, previous: null }), { onlyIf: { etagMatches: etag } });
        if (!moved) throw new Error("another copy moved the pointer meanwhile");
      }
      const named = [held.folder, held.folder === folder ? null : held.previous?.folder];
      const old = Date.now() - LEFT_BEHIND_MS;
      await removed(bucket, (key, uploaded) => key !== POINTER && !named.some((f) => f && key.startsWith(f))
        && ((before && key.startsWith(before)) || uploaded.getTime() < old));
    });
  }
}

async function copied(step, bucket, version, folder, name, sum, open) {
  // An archive in R2, {size, etag}: whole and MetaBrainz's, or an error.
  const key = folder + name, path = `${version}/${name}`;
  const { size, uploadId } = await step.do(`${name}: open`, PATIENCE, async () => {
    const answer = await ask(path, { headers: { Range: "bytes=0-0" } });
    await answer.body?.cancel();
    const size = Number(/^bytes 0-0\/(\d+)$/.exec(answer.headers.get("Content-Range") ?? "")?.[1]);
    if (!(size > 0)) throw new Error(`${path}: answered ${answer.status}, and no size`);
    const upload = await bucket.createMultipartUpload(key, { httpMetadata: { contentType: "application/octet-stream" } });
    return { size, uploadId: upload.uploadId };
  });
  open.set(key, uploadId);
  const parts = [], count = Math.ceil(size / PART);
  for (let i = 1; i <= count; i++) {
    parts.push(await step.do(`${name}: part ${i} of ${count}`, PATIENCE, async () => {
      const first = (i - 1) * PART, last = Math.min(i * PART, size) - 1;
      const answer = await ask(path, { headers: { Range: `bytes=${first}-${last}` } });
      const range = answer.headers.get("Content-Range");
      if (answer.status !== 206 || range !== `bytes ${first}-${last}/${size}`) {
        await answer.body?.cancel();
        throw new Error(`${path}: asked for ${first}-${last} of ${size}, answered ${answer.status} ${range}`);
      }
      const { partNumber, etag } = await bucket.resumeMultipartUpload(key, uploadId).uploadPart(i, answer.body);
      return { partNumber, etag };
    }));
    if (i < count) await step.sleep(`${name}: rest ${i}`, REST);
  }
  await step.do(`${name}: close`, PATIENCE, async () => {
    // An upload completes once: a try whose word was lost has left it whole
    if (!(await bucket.head(key))) await bucket.resumeMultipartUpload(key, uploadId).complete(parts);
  });
  open.delete(key);
  // Read back a part to a step, the hash going on from one step's result: an
  // isolate has 128 MB, and one pipe of 8 GB into a DigestStream keeps a hundred
  // bytes and more of each 4 KB until it ends (cloudflare/workerd#8901)
  let state = START;
  for (let i = 1; i <= count; i++) {
    state = await step.do(`${name}: read back ${i} of ${count}`, PATIENCE, async () => {
      const offset = (i - 1) * PART, length = Math.min(PART, size - offset);
      const object = await bucket.get(key, { range: { offset, length } });
      return hashed(state, object.body, length, i === count ? size : null);
    });
  }
  return step.do(`${name}: check`, PATIENCE, async () => {
    const got = state.map((word) => (word >>> 0).toString(16).padStart(8, "0")).join("");
    if (got !== sum) throw new NonRetryableError(`${path}: SHA-256 ${got}, MetaBrainz's is ${sum}`);
    return described(await bucket.head(key));
  });
}

async function ask(path, init = {}) {
  const answer = await fetch(`${SOURCE}/${path}`, { ...init, headers: { ...HEADERS, ...init.headers }, cache: "no-store" });
  if (answer.ok) return answer;
  await answer.body?.cancel();
  // It keeps a week of versions: one that left does not come back
  const gone = answer.status === 404 && path !== "LATEST";
  throw new (gone ? NonRetryableError : Error)(`${path}: ${answer.status}`);
}

function sumOf(sums, name) {
  // "<hex> *<name>", as sha256sum writes a line
  const line = sums.split("\n").map((l) => l.trim().split(/\s+\*?/)).find(([, file]) => file === name);
  if (!/^[0-9a-f]{64}$/.test(line?.[0] ?? "")) throw new NonRetryableError(`SHA256SUMS has no sum of ${name}`);
  return line[0];
}

const described = ({ size, httpEtag }) => ({ size, etag: httpEtag });

async function pointer(bucket) {
  const object = await bucket.get(POINTER);
  return object ? { held: await object.json(), etag: object.etag } : { held: null, etag: null };
}

async function removed(bucket, goes) {
  let cursor;
  do {
    const page = await bucket.list({ prefix: ROOT, cursor });
    const keys = page.objects.filter((o) => goes(o.key, o.uploaded)).map((o) => o.key);
    if (keys.length) await bucket.delete(keys);
    cursor = page.truncated ? page.cursor : null;
  } while (cursor);
}

// ---------------------------------------------------------------------------
// SHA-256 (FIPS 180-4), its state in the open: the runtime's own keeps it to itself
// ---------------------------------------------------------------------------

const START = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19].map((word) => word | 0);
const K = new Int32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);
const BLOCK = 64;
const W = new Int32Array(BLOCK);

async function hashed(state, stream, length, size) {
  // The state after `length` more bytes, whole blocks but for the file's last:
  // there `size`, the file's, ends the sum.
  const reader = stream.getReader(), held = new Uint8Array(1024 * BLOCK);
  let read = 0, filled = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    read += value.length;
    for (let at = 0; at < value.length;) {
      const taken = value.subarray(at, at + held.length - filled);
      held.set(taken, filled);
      at += taken.length;
      filled += taken.length;
      if (filled === held.length) {
        state = compressed(state, held);
        filled = 0;
      }
    }
  }
  if (read !== length) throw new Error(`${read} bytes read back of ${length}`);
  if (size === null) return compressed(state, held.subarray(0, filled));
  const end = new Uint8Array(Math.ceil((filled + 9) / BLOCK) * BLOCK);
  end.set(held.subarray(0, filled));
  end[filled] = 0x80;
  new DataView(end.buffer).setBigUint64(end.length - 8, 8n * BigInt(size));
  return compressed(state, end);
}

function compressed(state, bytes) {
  const words = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let [a0, b0, c0, d0, e0, f0, g0, h0] = state;
  for (let at = 0; at < bytes.byteLength; at += BLOCK) {
    for (let i = 0; i < 16; i++) W[i] = words.getInt32(at + 4 * i);
    for (let i = 16; i < 64; i++) {
      const x = W[i - 15], y = W[i - 2];
      W[i] = W[i - 16] + W[i - 7] + ((x >>> 7 | x << 25) ^ (x >>> 18 | x << 14) ^ x >>> 3)
        + ((y >>> 17 | y << 15) ^ (y >>> 19 | y << 13) ^ y >>> 10);
    }
    let a = a0, b = b0, c = c0, d = d0, e = e0, f = f0, g = g0, h = h0;
    for (let i = 0; i < 64; i++) {
      const t1 = (h + ((e >>> 6 | e << 26) ^ (e >>> 11 | e << 21) ^ (e >>> 25 | e << 7)) + (e & f ^ ~e & g) + K[i] + W[i]) | 0;
      const t2 = (((a >>> 2 | a << 30) ^ (a >>> 13 | a << 19) ^ (a >>> 22 | a << 10)) + (a & b ^ a & c ^ b & c)) | 0;
      h = g; g = f; f = e; e = (d + t1) | 0;
      d = c; c = b; b = a; a = (t1 + t2) | 0;
    }
    a0 = (a0 + a) | 0; b0 = (b0 + b) | 0; c0 = (c0 + c) | 0; d0 = (d0 + d) | 0;
    e0 = (e0 + e) | 0; f0 = (f0 + f) | 0; g0 = (g0 + g) | 0; h0 = (h0 + h) | 0;
  }
  return [a0, b0, c0, d0, e0, f0, g0, h0];
}

// ---------------------------------------------------------------------------
// What a node reads
// ---------------------------------------------------------------------------

export default {
  async fetch(request, env) {
    if (request.method !== "GET" && request.method !== "HEAD") return refused(405, { Allow: "GET, HEAD" });
    const [, version, name] = new URL(request.url).pathname.match(/^\/musicbrainz\/(?:([\d-]+)\/)?([A-Za-z0-9.-]+)$/) ?? [];
    const small = !version && (name === "LATEST" || name === "NOTICE");
    if (!small && !(VERSION.test(version) && (ARCHIVES.includes(name) || SUMS.includes(name)))) return refused(404);
    // Before anything is read: past ten million a month each read has its price
    // ("a:b:c", the first three groups of an IPv6 address: one customer's network)
    const address = request.headers.get("CF-Connecting-IP") ?? "";
    const network = address.includes(":") ? address.split(":").slice(0, 3).join(":") : address;
    if (!(await env.BRAKE_ADDRESS.limit({ key: network })).success) return refused(429, { "Retry-After": "60" });
    if (name === "NOTICE") return text(request, NOTICE);

    const { held } = await pointer(env.MIRROR);
    if (name === "LATEST") return held ? text(request, `${held.version}\n`) : refused(404);
    const offered = [held, held?.previous].find((v) => v?.version === version);
    return offered ? file(request, env.MIRROR, offered, name) : refused(404);
  },
};

async function file(request, bucket, offered, name) {
  const { size, etag } = offered.files[name];
  const headers = new Headers({
    "Content-Type": "application/octet-stream", "Content-Length": String(size), "Accept-Ranges": "bytes", ETag: etag,
    "Cache-Control": "public, max-age=86400, no-transform", "X-Content-Type-Options": "nosniff",
  });
  if (LICENCES[name]) headers.set("Link", `<${LICENCES[name]}>; rel="license"`);
  if (request.method === "HEAD") return new Response(null, { headers });

  // A Range under another file's ETag is one of another file: all of this one is the answer
  const ifRange = request.headers.get("If-Range");
  const range = !ifRange || ifRange === etag ? rangeOf(request.headers.get("Range"), size) : null;
  if (range && range.offset >= size) return refused(416, { "Content-Range": `bytes */${size}` });
  const object = await bucket.get(offered.folder + name, range ? { range } : {});
  if (!object) return refused(404);
  if (range) {
    headers.set("Content-Length", String(range.length));
    headers.set("Content-Range", `bytes ${range.offset}-${range.offset + range.length - 1}/${size}`);
  }
  return new Response(object.body, { status: range ? 206 : 200, headers });
}

function rangeOf(header, size) {
  // One range, as {offset, length}. Null, all of the file, for several, for
  // none and for what is none: a server may pass a Range over (RFC 9110, 14.2).
  const [, first, last] = /^bytes=(\d*)-(\d*)$/.exec(header?.trim() ?? "") ?? [];
  if (!first && !last) return null;
  if (!first) {
    const length = Math.min(Number(last), size);
    return { offset: size - length, length };
  }
  const offset = Number(first), end = last ? Math.min(Number(last), size - 1) : size - 1;
  return last && Number(last) < offset ? null : { offset, length: end - offset + 1 };
}

function text(request, body) {
  return new Response(request.method === "HEAD" ? null : body, {
    headers: { "Content-Type": "text/plain; charset=utf-8", "Content-Length": String(new TextEncoder().encode(body).length),
               "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" },
  });
}

const refused = (status, headers = {}) => new Response(null, { status, headers: { "Cache-Control": "no-store", ...headers } });
