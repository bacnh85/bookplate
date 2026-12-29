import assert from "node:assert/strict";
import {
  parseServerTimestamp,
  resolveResumeLocation,
  createReaderProgress,
} from "../web/js/reader_progress.js";

function makeFakeClock(initialNow = 1_700_000_000_000) {
  let nowMs = initialNow;
  let nextId = 1;
  const timers = new Map();
  return {
    timers,
    now() {
      return nowMs;
    },
    setTimeout(fn, delay) {
      const id = nextId++;
      timers.set(id, { id, at: nowMs + delay, fn });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    async advance(ms) {
      const target = nowMs + ms;
      while (true) {
        let next = null;
        for (const t of timers.values()) {
          if (t.at <= target && (!next || t.at < next.at || (t.at === next.at && t.id < next.id))) {
            next = t;
          }
        }
        if (!next) break;
        timers.delete(next.id);
        nowMs = next.at;
        next.fn();
        await Promise.resolve();
        await Promise.resolve();
      }
      nowMs = target;
    },
  };
}

function makeMemoryStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    data,
    get(key) {
      return data.has(key) ? data.get(key) : null;
    },
    set(key, value) {
      data.set(key, String(value));
    },
    remove(key) {
      data.delete(key);
    },
  };
}

// 1. parseServerTimestamp handles SQLite UTC, ISO Z/offset, empty, invalid
{
  assert.equal(parseServerTimestamp("2026-03-01 12:00:00"), Date.parse("2026-03-01T12:00:00Z"));
  assert.equal(parseServerTimestamp("2026-03-01T12:00:00Z"), Date.parse("2026-03-01T12:00:00Z"));
  assert.equal(parseServerTimestamp("2026-03-01T14:00:00+02:00"), Date.parse("2026-03-01T12:00:00Z"));
  assert.equal(parseServerTimestamp(""), 0);
  assert.equal(parseServerTimestamp(null), 0);
  assert.equal(parseServerTimestamp(undefined), 0);
  assert.equal(parseServerTimestamp("not-a-timestamp"), 0);
}

// 2. resolveResumeLocation uses newer-of with server clock offset
{
  const serverIso = "2026-03-01 12:00:10";
  const serverMs = Date.parse("2026-03-01T12:00:10Z");

  // Local clock is ahead by 10 minutes (+600_000ms), anchored with offset -600_000ms.
  // Adjusted localT = (serverMs + 600_000 - 5_000) + (-600_000) = serverMs - 5_000 < serverMs -> server wins.
  const storageServerNewer = makeMemoryStorage({
    "progress-7": "cfi-local",
    "progress-7-t": String(serverMs + 600_000 - 5_000),
    "progress-7-off": String(-600_000),
  });
  assert.equal(
    resolveResumeLocation({
      bookProgressCfi: "cfi-server",
      bookProgressAt: serverIso,
      storage: storageServerNewer,
      progressKey: "progress-7",
    }),
    "cfi-server",
  );

  // Adjusted localT = serverMs + 5_000 > serverMs -> local wins.
  const storageLocalNewer = makeMemoryStorage({
    "progress-7": "cfi-local",
    "progress-7-t": String(serverMs + 5_000),
    "progress-7-off": "0",
  });
  assert.equal(
    resolveResumeLocation({
      bookProgressCfi: "cfi-server",
      bookProgressAt: serverIso,
      storage: storageLocalNewer,
      progressKey: "progress-7",
    }),
    "cfi-local",
  );

  // Tie favors server.
  const storageTie = makeMemoryStorage({
    "progress-7": "cfi-local",
    "progress-7-t": String(serverMs),
    "progress-7-off": "0",
  });
  assert.equal(
    resolveResumeLocation({
      bookProgressCfi: "cfi-server",
      bookProgressAt: serverIso,
      storage: storageTie,
      progressKey: "progress-7",
    }),
    "cfi-server",
  );

  // Empty server CFI falls back to local even when server timestamp is newer.
  assert.equal(
    resolveResumeLocation({
      bookProgressCfi: "",
      bookProgressAt: serverIso,
      storage: storageTie,
      progressKey: "progress-7",
    }),
    "cfi-local",
  );

  // Missing local falls back to server even when localT would be higher.
  const storageEmpty = makeMemoryStorage({ "progress-7-t": String(serverMs + 99_999) });
  assert.equal(
    resolveResumeLocation({
      bookProgressCfi: "cfi-server",
      bookProgressAt: serverIso,
      storage: storageEmpty,
      progressKey: "progress-7",
    }),
    "cfi-server",
  );

  // Neither present returns null.
  assert.equal(
    resolveResumeLocation({
      bookProgressCfi: "",
      bookProgressAt: null,
      storage: makeMemoryStorage(),
      progressKey: "progress-7",
    }),
    null,
  );
}

// 3. createReaderProgress: debounced PUT, localStorage writes, clock-offset anchoring, resolveResume
{
  const storage = makeMemoryStorage();
  const baseNow = Date.parse("2026-03-01T12:00:00Z");
  const clock = makeFakeClock(baseNow);
  const requests = [];
  const transport = {
    async request(path, opts) {
      requests.push({ path, opts });
      return { updated_at: "2026-03-01 12:02:02" };
    },
  };

  const progress = createReaderProgress({
    bookId: 42,
    transport,
    storage,
    clock,
    debounceMs: 2000,
    retryMs: 2000,
    deepLinkReleaseMs: 600,
  });

  assert.equal(progress.progressKey, "progress-42");
  assert.equal(progress.recordLocation({ cfi: "cfi-1", pct: 10 }), true);
  assert.equal(storage.get("progress-42"), "cfi-1");
  assert.equal(storage.get("progress-42-pct"), "10");
  assert.equal(storage.get("progress-42-t"), String(baseNow));
  assert.equal(requests.length, 0);

  // Rapid update resets debounce timer.
  await clock.advance(1500);
  assert.equal(progress.recordLocation({ cfi: "cfi-2", pct: 25 }), true);
  await clock.advance(1500);
  assert.equal(requests.length, 0, "timer must have reset on second location");

  await clock.advance(500);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].path, "/api/books/42/progress");
  assert.equal(requests[0].opts.method, "PUT");
  assert.equal(requests[0].opts.keepalive, true);
  assert.deepEqual(requests[0].opts.json, { cfi: "cfi-2", pct: 25 });

  // Server replied 2026-03-01 12:02:02 while local clock is 12:00:03.5 (delta = +118_500ms).
  assert.equal(
    Number(storage.get("progress-42-off")),
    Date.parse("2026-03-01T12:02:02Z") - clock.now(),
  );

  // Calling flush with nothing pending does not issue a duplicate PUT.
  await progress.flush();
  assert.equal(requests.length, 1);

  // resolveResume delegates to newer-of using instance progressKey + storage.
  assert.equal(
    progress.resolveResume({ progressCfi: "cfi-old", progressAt: "2026-03-01 12:01:00" }),
    "cfi-2",
  );
  assert.equal(
    progress.resolveResume({ progressCfi: "cfi-new", progressAt: "2026-03-01 12:05:00" }),
    "cfi-new",
  );

  progress.dispose();
}

// 4. In-flight newer location is preserved when earlier PUT resolves
{
  const storage = makeMemoryStorage();
  const clock = makeFakeClock(1000);
  let resolveFirst;
  const requests = [];
  const transport = {
    request(path, opts) {
      requests.push({ path, opts });
      if (requests.length === 1) {
        return new Promise((resolve) => { resolveFirst = resolve; });
      }
      return Promise.resolve({ updated_at: "2026-03-01 12:00:00" });
    },
  };

  const progress = createReaderProgress({ bookId: 9, transport, storage, clock });
  progress.recordLocation({ cfi: "cfi-a", pct: 10 });
  const firstFlush = progress.flush();
  assert.equal(requests.length, 1);

  progress.recordLocation({ cfi: "cfi-b", pct: 20 });
  resolveFirst({ updated_at: "2026-03-01 12:00:00" });
  await firstFlush;

  await progress.flush();
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[1].opts.json, { cfi: "cfi-b", pct: 20 });
  progress.dispose();
}

// 5. 4xx (including 401) drops pendingPos and does NOT retry
{
  for (const status of [400, 401, 422]) {
    const storage = makeMemoryStorage();
    const clock = makeFakeClock(1000);
    let calls = 0;
    const transport = {
      async request() {
        calls += 1;
        const err = new Error(status === 401 ? "signed out" : "bad request");
        err.status = status;
        throw err;
      },
    };
    const progress = createReaderProgress({ bookId: 5, transport, storage, clock, retryMs: 2000 });
    progress.recordLocation({ cfi: "cfi-bad", pct: 50 });
    await progress.flush();
    assert.equal(calls, 1);
    assert.equal(clock.timers.size, 0, `status ${status} must not schedule retry`);
    await clock.advance(10_000);
    assert.equal(calls, 1, `status ${status} must not retry`);
    await progress.flush();
    assert.equal(calls, 1, `status ${status} must clear pendingPos`);
    progress.dispose();
  }
}

// 6. 5xx and network errors retain pendingPos and retry after retryMs
{
  for (const makeErr of [
    () => Object.assign(new Error("Internal Server Error"), { status: 500 }),
    () => new TypeError("Failed to fetch"),
  ]) {
    const storage = makeMemoryStorage();
    const clock = makeFakeClock(1000);
    let calls = 0;
    const transport = {
      async request() {
        calls += 1;
        if (calls === 1) throw makeErr();
        return { updated_at: "2026-03-01 12:00:05" };
      },
    };
    const progress = createReaderProgress({ bookId: 12, transport, storage, clock, retryMs: 2000 });
    progress.recordLocation({ cfi: "cfi-retry", pct: 40 });
    await progress.flush();
    assert.equal(calls, 1);
    assert.equal(clock.timers.size, 1, "transient error must schedule retry");
    await clock.advance(1999);
    assert.equal(calls, 1);
    await clock.advance(1);
    assert.equal(calls, 2);
    assert.equal(clock.timers.size, 0, "successful retry clears timers");
    await progress.flush();
    assert.equal(calls, 2, "successful retry clears pendingPos");
    progress.dispose();
  }
}

// 7. Deep-link suppression: no-op while suppressed, immediate release if !jumped, delayed if jumped
{
  const storage = makeMemoryStorage();
  const clock = makeFakeClock(1000);
  const requests = [];
  const transport = {
    async request(path, opts) {
      requests.push({ path, opts });
      return {};
    },
  };
  const progress = createReaderProgress({
    bookId: 3,
    transport,
    storage,
    clock,
    debounceMs: 2000,
    deepLinkReleaseMs: 600,
  });

  progress.beginDeepLink();
  assert.equal(progress.isSuppressed(), true);
  assert.equal(progress.recordLocation({ cfi: "cfi-deep", pct: 80 }), false);
  assert.equal(storage.get("progress-3"), null);
  assert.equal(clock.timers.size, 0);

  // !jumped releases immediately
  progress.endDeepLink({ jumped: false });
  assert.equal(progress.isSuppressed(), false);
  assert.equal(progress.recordLocation({ cfi: "cfi-ok", pct: 12 }), true);
  assert.equal(storage.get("progress-3"), "cfi-ok");

  // jumped holds suppression for deepLinkReleaseMs
  progress.beginDeepLink();
  progress.endDeepLink({ jumped: true });
  assert.equal(progress.isSuppressed(), true);
  await clock.advance(599);
  assert.equal(progress.isSuppressed(), true);
  assert.equal(progress.recordLocation({ cfi: "cfi-ignored", pct: 99 }), false);
  await clock.advance(1);
  assert.equal(progress.isSuppressed(), false);
  assert.equal(progress.recordLocation({ cfi: "cfi-after", pct: 15 }), true);

  progress.dispose();
  assert.equal(clock.timers.size, 0);
}

// 8. dispose() cancels timers and prevents retry from an in-flight failure
{
  const storage = makeMemoryStorage();
  const clock = makeFakeClock(1000);
  let rejectReq;
  const transport = {
    request() {
      return new Promise((_resolve, reject) => { rejectReq = reject; });
    },
  };
  const progress = createReaderProgress({ bookId: 8, transport, storage, clock, retryMs: 2000 });
  progress.recordLocation({ cfi: "cfi-1", pct: 5 });
  const pending = progress.flush();
  progress.dispose();
  rejectReq(new TypeError("offline"));
  await pending;
  assert.equal(clock.timers.size, 0, "dispose must prevent post-dispose retry timers");
}

// 9. Concurrent flush() deduplicates same pendingPos (e.g. pagehide + visibilitychange)
{
  const storage = makeMemoryStorage();
  const clock = makeFakeClock(1000);
  let resolveReq;
  let calls = 0;
  const transport = {
    request() {
      calls += 1;
      return new Promise((resolve) => { resolveReq = resolve; });
    },
  };
  const progress = createReaderProgress({ bookId: 14, transport, storage, clock });
  progress.recordLocation({ cfi: "cfi-once", pct: 30 });
  const f1 = progress.flush();
  const f2 = progress.flush();
  assert.equal(calls, 1, "concurrent flush() must not issue duplicate PUTs for the same pendingPos");
  resolveReq({ updated_at: "2026-03-01 12:00:05" });
  const [r1, r2] = await Promise.all([f1, f2]);
  assert.equal(r1, true);
  assert.equal(r2, true);
  assert.equal(calls, 1);
  progress.dispose();
}

// 10. flush() while an earlier PUT is in flight flushes newer pendingPos after settlement
{
  const storage = makeMemoryStorage();
  const clock = makeFakeClock(1000);
  let resolveFirst;
  const sent = [];
  const transport = {
    request(_path, opts) {
      sent.push(opts.json);
      if (sent.length === 1) {
        return new Promise((resolve) => { resolveFirst = resolve; });
      }
      return Promise.resolve({ updated_at: "2026-03-01 12:00:05" });
    },
  };
  const progress = createReaderProgress({ bookId: 15, transport, storage, clock });
  progress.recordLocation({ cfi: "cfi-1", pct: 10 });
  const f1 = progress.flush();
  progress.recordLocation({ cfi: "cfi-2", pct: 20 });
  const f2 = progress.flush();
  const f3 = progress.flush();
  assert.equal(sent.length, 1, "second flush must wait for in-flight PUT");
  resolveFirst({ updated_at: "2026-03-01 12:00:02" });
  await Promise.all([f1, f2, f3]);
  assert.deepEqual(sent, [
    { cfi: "cfi-1", pct: 10 },
    { cfi: "cfi-2", pct: 20 },
  ]);
  progress.dispose();
}

// 11. Stale transient error (5xx / network) does not clobber newer pendingPos debounce timer
{
  for (const makeErr of [
    () => Object.assign(new Error("Server Error"), { status: 500 }),
    () => new TypeError("Network down"),
  ]) {
    const storage = makeMemoryStorage();
    const clock = makeFakeClock(1000);
    let rejectFirst;
    const sent = [];
    const transport = {
      request(_path, opts) {
        sent.push(opts.json);
        if (sent.length === 1) {
          return new Promise((_resolve, reject) => { rejectFirst = reject; });
        }
        return Promise.resolve({ updated_at: "2026-03-01 12:00:10" });
      },
    };
    const progress = createReaderProgress({
      bookId: 16,
      transport,
      storage,
      clock,
      debounceMs: 5000,
      retryMs: 1000,
    });
    progress.recordLocation({ cfi: "cfi-old", pct: 10 });
    const f1 = progress.flush();
    await clock.advance(200);
    progress.recordLocation({ cfi: "cfi-new", pct: 50 });
    rejectFirst(makeErr());
    await f1;

    // Must NOT fire at retryMs (1000ms) — must wait for cfi-new's 5000ms debounce timer.
    await clock.advance(1500);
    assert.equal(sent.length, 1, "stale transient failure must not schedule retry over newer debounce");
    await clock.advance(3500);
    assert.equal(sent.length, 2);
    assert.deepEqual(sent[1], { cfi: "cfi-new", pct: 50 });
    progress.dispose();
  }
}

// 12. Stale 4xx (including 401) must not clear a newer pendingPos
{
  for (const status of [400, 401]) {
    const storage = makeMemoryStorage();
    const clock = makeFakeClock(1000);
    let rejectFirst;
    const sent = [];
    const transport = {
      request(_path, opts) {
        sent.push(opts.json);
        if (sent.length === 1) {
          return new Promise((_resolve, reject) => { rejectFirst = reject; });
        }
        return Promise.resolve({ updated_at: "2026-03-01 12:00:10" });
      },
    };
    const progress = createReaderProgress({ bookId: 17, transport, storage, clock });
    progress.recordLocation({ cfi: "cfi-old", pct: 10 });
    const f1 = progress.flush();
    progress.recordLocation({ cfi: "cfi-new", pct: 60 });
    rejectFirst(Object.assign(new Error("client error"), { status }));
    await f1;

    await progress.flush();
    assert.deepEqual(sent, [
      { cfi: "cfi-old", pct: 10 },
      { cfi: "cfi-new", pct: 60 },
    ], `stale ${status} must not clear newer pendingPos`);
    progress.dispose();
  }
}

// 13. Outbox + active session tracking: enqueues offline with status feedback, zero double counting
{
  const storage = makeMemoryStorage();
  const baseMs = Date.parse("2026-04-01T12:00:00.000Z");
  const clock = makeFakeClock(baseMs);
  const statuses = [];
  const queued = [];
  let drainCalls = 0;
  let online = false;
  const sent = [];

  const outbox = {
    async enqueue(op) {
      const prev = queued.find((q) => q.op === "progress" && q.bookId === op.bookId);
      if (prev) {
        prev.cfi = op.cfi;
        prev.pct = op.pct;
        prev.clientTs = op.clientTs;
        prev.sessionMinutes = Math.round(((prev.sessionMinutes || 0) + (op.sessionMinutes || 0)) * 100) / 100;
      } else {
        queued.push({ ...op });
      }
    },
    async clearProgress(bookId) {
      const idx = queued.findIndex((q) => q.op === "progress" && q.bookId === bookId);
      if (idx >= 0) queued.splice(idx, 1);
    },
    async drain({ transport }) {
      drainCalls++;
      if (!online) return { synced: 0, remaining: queued.length, stopped: true };
      const copy = [...queued];
      for (const item of copy) {
        await transport.request(`/api/books/${item.bookId}/progress`, {
          method: "PUT",
          json: {
            cfi: item.cfi,
            pct: item.pct,
            client_ts: item.clientTs,
            ...(item.sessionMinutes > 0 ? { session_minutes: item.sessionMinutes } : {}),
          },
        });
      }
      queued.length = 0;
      return { synced: copy.length, remaining: 0, stopped: false };
    },
  };

  const transport = {
    async request(_path, opts) {
      if (!online) throw new TypeError("Failed to fetch");
      sent.push(opts.json);
      return { updated_at: "2026-04-01 12:10:00" };
    },
  };

  const progress = createReaderProgress({
    bookId: 21,
    transport,
    storage,
    clock,
    outbox,
    onStatus: (msg) => statuses.push(msg),
    debounceMs: 1000,
    retryMs: 5000,
  });

  // First page turn at T=0, then second at T+4min, offline flush
  progress.recordLocation({ cfi: "cfi-1", pct: 10 });
  await clock.advance(4 * 60 * 1000);
  progress.recordLocation({ cfi: "cfi-2", pct: 20 });
  await clock.advance(1000); // debounce fires -> fails offline

  assert.equal(queued.length, 1);
  assert.equal(queued[0].cfi, "cfi-2");
  assert.equal(queued[0].pct, 20);
  assert.equal(queued[0].sessionMinutes, 4);
  assert.equal(statuses.at(-1), "Saved offline — will sync");

  // Third page turn at T+9min (another 5 min offline, note 4m1s + ~4m59s)
  await clock.advance(5 * 60 * 1000);
  progress.recordLocation({ cfi: "cfi-3", pct: 35 });
  await clock.advance(1000);

  assert.equal(queued.length, 1);
  assert.equal(queued[0].cfi, "cfi-3");
  assert.equal(queued[0].pct, 35);
  assert.ok(queued[0].sessionMinutes >= 8.9 && queued[0].sessionMinutes <= 9.1, `got ${queued[0].sessionMinutes}`);

  // Reconnect and drain -> single PUT with all accumulated offline minutes
  online = true;
  await outbox.drain({ transport });
  assert.equal(sent.length, 1);
  assert.equal(sent[0].cfi, "cfi-3");
  assert.equal(sent[0].pct, 35);
  assert.ok(sent[0].session_minutes >= 8.9 && sent[0].session_minutes <= 9.1);
  assert.ok(typeof sent[0].client_ts === "string" && sent[0].client_ts.endsWith("Z"));
  assert.ok(drainCalls >= 1);

  progress.dispose();
}

// 14. Active reading heartbeats emit idle-capped duration_sec even when pct is unchanged
{
  const storage = makeMemoryStorage();
  const baseMs = Date.parse("2026-04-02T10:00:00.000Z");
  const clock = makeFakeClock(baseMs);
  const sent = [];
  const transport = {
    async request(_path, opts) {
      sent.push(opts.json);
      return { updated_at: "2026-04-02 10:05:00" };
    },
  };
  const progress = createReaderProgress({
    bookId: 42,
    transport,
    storage,
    clock,
    debounceMs: 1000,
    heartbeatMs: 60_000,
    idleTimeoutMs: 120_000,
  });

  // Start reading at 12%
  progress.recordLocation({ cfi: "cfi-12", pct: 12 });
  await clock.advance(1000);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].pct, 12);

  // User stays active (no pct change) for 60s -> heartbeat fires with duration_sec
  await clock.advance(30_000);
  progress.recordActivity();
  await clock.advance(30_000);
  assert.ok(sent.length >= 2, `expected heartbeat PUT, got ${sent.length}`);
  assert.equal(sent[1].pct, 12);
  assert.equal(sent[1].cfi, "cfi-12");
  assert.ok(sent[1].duration_sec >= 58 && sent[1].duration_sec <= 62, `got duration_sec=${sent[1].duration_sec}`);

  // Hide tab -> pauses active accumulation; idle beyond timeout does not accrue
  progress.setActive(false);
  const countAfterHide = sent.length;
  await clock.advance(10 * 60_000); // 10 minutes hidden
  assert.equal(sent.length, countAfterHide, "hidden tab must not send heartbeats");

  // Re-show tab and wait past idleTimeoutMs without activity -> no unbounded time accrued
  progress.setActive(true);
  await clock.advance(5 * 60_000);
  const totalDurAfterIdle = sent.slice(countAfterHide).reduce((s, p) => s + (p.duration_sec || 0), 0);
  assert.ok(totalDurAfterIdle <= 125, `idle time must be capped at idleTimeoutMs, got ${totalDurAfterIdle}`);

  progress.dispose();
}

// 15. Live PUT success must not subtract live minutes from an older queued outbox entry
//     and must not clear sync status while other outbox ops remain pending.
{
  const storage = makeMemoryStorage();
  const baseMs = Date.parse("2026-04-02T12:00:00.000Z");
  const clock = makeFakeClock(baseMs);
  const statuses = [];
  const clearedArgs = [];
  const pendingOps = [
    { key: "progress:55", op: "progress", bookId: 55, cfi: "c-old", pct: 10, clientTs: "2026-04-02T11:55:00.000Z", sessionMinutes: 5 },
    { key: "anno-create:c1", op: "annotation_create", bookId: 55, clientId: "c1" },
  ];
  const outbox = {
    async enqueue(op) { pendingOps.push(op); },
    async list() { return pendingOps; },
    async clearProgress(_bookId, opts) { clearedArgs.push(opts); },
    async drain() { return { synced: 0, remaining: pendingOps.length, stopped: true }; },
  };
  const transport = {
    async request() {
      return { updated_at: "2026-04-02 12:03:00" };
    },
  };
  const progress = createReaderProgress({
    bookId: 55,
    transport,
    storage,
    clock,
    outbox,
    onStatus: (s) => statuses.push(s),
    debounceMs: 500,
  });
  progress.recordLocation({ cfi: "c-new", pct: 25 });
  await clock.advance(3 * 60_000);
  progress.recordLocation({ cfi: "c-new-2", pct: 30 });
  await clock.advance(500);

  assert.ok(clearedArgs.length >= 1, "clearProgress should be invoked on live PUT success");
  assert.equal(clearedArgs.at(-1).sentSessionMinutes, 0, "live PUT must not subtract its live minutes from queued outbox entry");
  assert.equal(statuses.includes(""), false, "must not clear status while outbox ops remain pending");
  progress.dispose();
}

// 16. Repeated outbox drain failure reschedules retry with bounded backoff
{
  const storage = makeMemoryStorage();
  const baseMs = Date.parse("2026-04-02T13:00:00.000Z");
  const clock = makeFakeClock(baseMs);
  let drainCalls = 0;
  const outbox = {
    async enqueue() {},
    async list() { return [{ key: "progress:66", op: "progress", bookId: 66 }]; },
    async clearProgress() {},
    async drain() {
      drainCalls += 1;
      return { synced: 0, remaining: 1, stopped: true };
    },
  };
  const transport = {
    async request() {
      throw new TypeError("offline");
    },
  };
  const progress = createReaderProgress({
    bookId: 66,
    transport,
    storage,
    clock,
    outbox,
    debounceMs: 100,
    retryMs: 1000,
  });
  progress.recordLocation({ cfi: "c-off", pct: 15 });
  await clock.advance(100);
  assert.equal(drainCalls, 0);
  await clock.advance(1000);
  assert.equal(drainCalls, 1, "first drain attempt fires after retryMs");
  await clock.advance(1000);
  assert.equal(drainCalls, 1, "second attempt backs off past retryMs");
  await clock.advance(1000);
  assert.equal(drainCalls, 2, "second drain attempt fires after 2x backoff");
  progress.dispose();
}

// 17. Drain retry uses a separate timer from debounced PUTs so neither clobbers the other
{
  const storage = makeMemoryStorage();
  const baseMs = Date.parse("2026-04-02T14:00:00.000Z");
  const clock = makeFakeClock(baseMs);
  const putPayloads = [];
  let releaseDrain = null;
  let drainCalls = 0;
  let failFirst = true;
  const outbox = {
    async enqueue() {},
    async list() { return [{ key: "progress:77", op: "progress", bookId: 77 }]; },
    async clearProgress() {},
    drain() {
      drainCalls += 1;
      return new Promise((resolve) => {
        releaseDrain = () => resolve({ synced: 0, remaining: 1, stopped: true });
      });
    },
  };
  const transport = {
    async request(_path, opts) {
      if (failFirst) {
        failFirst = false;
        throw new TypeError("offline");
      }
      putPayloads.push(opts.json);
      return { updated_at: "2026-04-02 14:00:10" };
    },
  };
  const progress = createReaderProgress({
    bookId: 77,
    transport,
    storage,
    clock,
    outbox,
    debounceMs: 500,
    retryMs: 1000,
  });

  // Trigger offline enqueue + schedule first drain retry
  progress.recordLocation({ cfi: "c-off", pct: 10 });
  await clock.advance(500);
  await clock.advance(1000);
  assert.equal(drainCalls, 1);

  // While drain() is in flight, record a new location (debounced flush on putTimer)
  progress.recordLocation({ cfi: "c-live", pct: 20 });
  // Resolving drain with remaining > 0 must NOT cancel putTimer
  releaseDrain();
  await clock.advance(500);
  assert.equal(putPayloads.length, 1, "debounced live PUT must not be clobbered by drain retry");
  assert.equal(putPayloads[0].cfi, "c-live");
  progress.dispose();
}

// 18. Successful live PUT while outbox items remain still arms drain retry
{
  const storage = makeMemoryStorage();
  const baseMs = Date.parse("2026-04-02T15:00:00.000Z");
  const clock = makeFakeClock(baseMs);
  let remainingOps = [{ key: "anno-create:c1", op: "annotation_create", bookId: 88, clientId: "c1" }];
  let drainCalls = 0;
  const statuses = [];
  const outbox = {
    async enqueue() {},
    async list() { return remainingOps; },
    async clearProgress() {},
    async drain() {
      drainCalls += 1;
      remainingOps = [];
      return { synced: 1, remaining: 0, stopped: false };
    },
  };
  const transport = {
    async request() {
      return { updated_at: "2026-04-02 15:00:05" };
    },
  };
  const progress = createReaderProgress({
    bookId: 88,
    transport,
    storage,
    clock,
    outbox,
    onStatus: (s) => statuses.push(s),
    debounceMs: 200,
    retryMs: 500,
  });

  progress.recordLocation({ cfi: "c-live", pct: 40 });
  await clock.advance(200);
  assert.equal(drainCalls, 0);
  await clock.advance(500);
  assert.equal(drainCalls, 1, "live PUT with remaining outbox ops must arm drainTimer");
  assert.equal(statuses.at(-1), "");
  progress.dispose();
}

console.log("test_reader_progress OK");
