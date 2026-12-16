// The Durable Object runtime as Sautium's Worker harnesses emulate it
// (worker_harness.mjs drives worker/verify.js, lastfm_worker_harness.mjs
// worker/lastfm.js): an object's SQL runs for real on node:sqlite, and only
// the storage handle, its transaction and its alarm are emulated.

// SQL handles for the Durable Objects: each class the Worker exports runs
// in-process on node:sqlite — its SQL is exercised for real, only the storage
// handle is emulated. `trace`, when set to an array, collects every statement
// and its parameters; `failOn`, when set to a pattern, makes a statement
// that matches it fail as a full disk would.
export function sqlHandle(db) {
  const handle = {
    trace: null,
    failOn: null,
    exec(query, ...bound) {
      // A BLOB is bound as Cloudflare's SQL takes it, an ArrayBuffer;
      // node:sqlite takes a view of one
      const params = bound.map((p) => (p instanceof ArrayBuffer ? new Uint8Array(p) : p));
      if (handle.trace) handle.trace.push([query, params]);
      if (handle.failOn && handle.failOn.test(query)) throw new Error("SQLITE_FULL: database or disk is full");
      const stmt = db.prepare(query);
      const rows = /^\s*SELECT|\bRETURNING\b/i.test(query) ? stmt.all(...params) : (stmt.run(...params), []);
      return { toArray: () => rows, one: () => rows[0] };
    },
  };
  return handle;
}
export function objectOf(Cls, db, objEnv = {}) {
  let alarmAt = null;
  const storage = {
    sql: sqlHandle(db),
    async getAlarm() { return alarmAt; },
    async setAlarm(t) { alarmAt = Number(t); },
    transactionSync(fn) {
      db.exec("BEGIN");
      try {
        const result = fn();
        db.exec("COMMIT");
        return result;
      } catch (e) {
        db.exec("ROLLBACK");
        throw e;
      }
    },
  };
  let ready;
  const obj = new Cls({ storage, blockConcurrencyWhile: (fn) => { ready = fn(); } }, objEnv);
  const stub = { fetch: (url, init) => obj.fetch(url instanceof Request ? url : new Request(url, init)) };
  // fire(): the alarm runs as Cloudflare runs one — one at a time, spent as
  // it fires, so only a handler that sets it again leaves one; a handler
  // that throws has it retried. Cloudflare retries it from 2 s on, six times
  // at most; here the retry is left set for the test to fire, and no test
  // depends on its timing or its limit.
  let firing = Promise.resolve();
  const fire = () => {
    const run = firing.then(async () => {
      alarmAt = null;
      try {
        await obj.alarm();
      } catch (e) {
        if (alarmAt === null) alarmAt = Date.now();
        throw e;
      }
    });
    firing = run.catch(() => {});
    return run;
  };
  return { obj, stub, db, sql: storage.sql, ready, alarm: () => alarmAt, fire,
           namespace: { idFromName: (name) => name, get: () => stub } };
}
