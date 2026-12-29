import assert from "node:assert/strict";
import { createDownloadQueue, formatQuota } from "../web/js/download_queue.js";

function createFakeScheduler() {
  let nextId = 1;
  const intervals = new Map();
  return {
    setInterval(fn, ms) {
      const id = nextId++;
      intervals.set(id, { fn, ms });
      return id;
    },
    clearInterval(id) {
      intervals.delete(id);
    },
    get activeCount() {
      return intervals.size;
    },
    get intervalsMs() {
      return [...intervals.values()].map((x) => x.ms);
    },
    async tick() {
      const fns = [...intervals.values()].map((x) => x.fn);
      for (const fn of fns) await fn();
    },
  };
}

function createFakeTransport(handlers) {
  const calls = [];
  return {
    calls,
    async request(path, opts = {}) {
      const method = (opts.method || "GET").toUpperCase();
      const entry = { path, method, json: opts.json };
      calls.push(entry);
      const result = await handlers(entry);
      return result;
    },
  };
}

// Slice 1: enqueue routes arbitrary sources and forwards enriched metadata
{
  const scheduler = createFakeScheduler();
  const transport = createFakeTransport(({ path, method, json }) => {
    if (method === "POST" && path.startsWith("/api/sources/")) {
      return { id: 1, zlib_id: String(json.id), status: "queued", source: path.split("/")[3] };
    }
    if (method === "GET" && path === "/api/zlib/queue") return { jobs: [] };
    return {};
  });
  const q = createDownloadQueue({ transport, scheduler });

  const job1 = await q.enqueue({
    id: "42",
    source: "zlib",
    name: "Dune",
    authors: "Frank Herbert",
    cover: "https://example.com/dune.jpg",
    extension: "epub",
    size: "2 MB",
    isbn: "9780441172719",
    year: "1965",
    language: "English",
    publisher: "Ace",
    description: "Classic sci-fi",
  });
  assert.equal(job1.status, "queued");
  assert.equal(transport.calls[0].path, "/api/sources/zlibrary/queue");
  assert.deepEqual(transport.calls[0].json, {
    id: "42",
    name: "Dune",
    authors: "Frank Herbert",
    cover: "https://example.com/dune.jpg",
    extension: "epub",
    size: "2 MB",
    isbn: "9780441172719",
    year: "1965",
    language: "English",
    publisher: "Ace",
    description: "Classic sci-fi",
  });

  await q.enqueue({ id: "md5abc", source: "libgen", name: "LibGen Book" });
  await q.enqueue({ id: "c1", source: "my-custom source", name: "Custom Book" });
  await q.enqueue({ id: "d1", name: "Default Source Book" });

  const postCalls = transport.calls.filter((c) => c.method === "POST");
  assert.deepEqual(postCalls.map((c) => c.path), [
    "/api/sources/zlibrary/queue",
    "/api/sources/libgen/queue",
    "/api/sources/my-custom%20source/queue",
    "/api/sources/zlibrary/queue",
  ]);

  q.resetSession();
  assert.equal(scheduler.activeCount, 0);
}

// Slice 2: instant-fail retry once, honest post-retry state
{
  const scheduler = createFakeScheduler();
  // Case A: retry returns full queued job
  const t1 = createFakeTransport(({ path, method }) => {
    if (method === "POST" && path.endsWith("/queue")) {
      return { id: 9, zlib_id: "42", status: "failed", error: "transient" };
    }
    if (method === "POST" && path === "/api/zlib/queue/9/retry") {
      return { id: 9, zlib_id: "42", status: "queued", error: "" };
    }
    return { jobs: [] };
  });
  const q1 = createDownloadQueue({ transport: t1, scheduler });
  const r1 = await q1.enqueue({ id: "42", source: "zlibrary", name: "Book" });
  assert.equal(r1.status, "queued");
  assert.equal(t1.calls.filter((c) => c.path.endsWith("/retry")).length, 1);

  // Case B: retry returns real backend { ok: true }
  const t2 = createFakeTransport(({ path, method }) => {
    if (method === "POST" && path.endsWith("/queue")) {
      return { id: 10, zlib_id: "43", status: "failed", error: "transient" };
    }
    if (method === "POST" && path === "/api/zlib/queue/10/retry") {
      return { ok: true };
    }
    return { jobs: [] };
  });
  const q2 = createDownloadQueue({ transport: t2, scheduler });
  const r2 = await q2.enqueue({ id: "43", source: "libgen", name: "Book 2" });
  assert.equal(r2.status, "queued");
  assert.equal(r2.error, "");
  assert.equal(t2.calls.filter((c) => c.path.endsWith("/retry")).length, 1);

  // Case C: retry still returns failed
  const t3 = createFakeTransport(({ path, method }) => {
    if (method === "POST" && path.endsWith("/queue")) {
      return { id: 11, zlib_id: "44", status: "failed", error: "quota exhausted" };
    }
    if (method === "POST" && path === "/api/zlib/queue/11/retry") {
      return { id: 11, zlib_id: "44", status: "failed", error: "quota exhausted" };
    }
    return { jobs: [] };
  });
  const q3 = createDownloadQueue({ transport: t3, scheduler });
  const r3 = await q3.enqueue({ id: "44", source: "zlibrary", name: "Book 3" });
  assert.equal(r3.status, "failed");
  assert.equal(r3.error, "quota exhausted");
  assert.equal(t3.calls.filter((c) => c.path.endsWith("/retry")).length, 1);

  // Case D: retry returns empty / ok:false — must stay honestly failed
  const t4 = createFakeTransport(({ path, method }) => {
    if (method === "POST" && path.endsWith("/queue")) {
      return { id: 12, zlib_id: "45", status: "failed", error: "blocked" };
    }
    if (method === "POST" && path === "/api/zlib/queue/12/retry") {
      return {};
    }
    return { jobs: [] };
  });
  const q4 = createDownloadQueue({ transport: t4, scheduler });
  const r4 = await q4.enqueue({ id: "45", source: "zlibrary", name: "Book 4" });
  assert.equal(r4.status, "failed");
  assert.equal(r4.error, "blocked");
}

// Slice 3: polling lifecycle, snapshots, subscribers, getJob, dialogOpen
{
  const scheduler = createFakeScheduler();
  let jobs = [{ id: 1, zlib_id: "100", status: "queued", title: "Book A" }];
  const transport = createFakeTransport(({ path, method }) => {
    if (method === "GET" && path === "/api/zlib/queue") return { jobs: jobs.map((j) => ({ ...j })) };
    if (method === "GET" && path === "/api/zlib/limits") return { daily_remaining: 7, daily_allowed: 10 };
    return {};
  });
  const q = createDownloadQueue({ transport, scheduler });
  const snapshots = [];
  const unsub = q.subscribe((s) => snapshots.push(s));

  await q.refresh();
  assert.equal(q.getSnapshot().activeCount, 1);
  assert.equal(q.getSnapshot().polling, true);
  assert.equal(scheduler.activeCount, 1);
  assert.deepEqual(scheduler.intervalsMs, [3000]);
  assert.equal(q.getJob(100)?.title, "Book A");
  assert.equal(q.getJob("missing"), null);
  assert.equal(snapshots.length, 1);

  // Transition to terminal stops polling
  jobs = [{ id: 1, zlib_id: "100", status: "done", title: "Book A", in_library: 1 }];
  await scheduler.tick();
  assert.equal(q.getSnapshot().activeCount, 0);
  assert.equal(q.getSnapshot().polling, false);
  assert.equal(scheduler.activeCount, 0);

  // Opening dialog starts polling even with no active jobs; closing stops it
  q.setDialogOpen(true);
  assert.equal(q.getSnapshot().dialogOpen, true);
  assert.equal(q.getSnapshot().polling, true);
  assert.equal(scheduler.activeCount, 1);

  q.setDialogOpen(false);
  assert.equal(q.getSnapshot().dialogOpen, false);
  assert.equal(q.getSnapshot().polling, false);
  assert.equal(scheduler.activeCount, 0);

  // Unsubscribe stops notifications
  const countBefore = snapshots.length;
  unsub();
  await q.refresh();
  assert.equal(snapshots.length, countBefore);
}

// Slice 4: quota refresh triggers (no redundant polling during steady downloads)
{
  const scheduler = createFakeScheduler();
  let jobs = [{ id: 1, zlib_id: "200", status: "queued" }];
  let limitsResponse = { daily_remaining: 8, daily_allowed: 10 };
  let canQuota = true;
  const transport = createFakeTransport(({ path, method }) => {
    if (method === "GET" && path === "/api/zlib/queue") return { jobs: jobs.map((j) => ({ ...j })) };
    if (method === "GET" && path === "/api/zlib/limits") return limitsResponse;
    return {};
  });
  const q = createDownloadQueue({
    transport,
    scheduler,
    canFetchQuota: () => canQuota,
  });
  const limitCalls = () => transport.calls.filter((c) => c.path === "/api/zlib/limits").length;

  await q.refresh();
  assert.equal(limitCalls(), 0, "initial refresh with dialog closed should not fetch quota");

  // Steady download transitions must NOT poll quota
  jobs = [{ id: 1, zlib_id: "200", status: "downloading" }];
  await scheduler.tick();
  jobs = [{ id: 1, zlib_id: "200", status: "processing" }];
  await scheduler.tick();
  assert.equal(limitCalls(), 0, "steady download ticks should not poll quota");

  const flush = () => new Promise((r) => setImmediate(r));

  // Transition to done triggers quota refresh
  jobs = [{ id: 1, zlib_id: "200", status: "done" }];
  await scheduler.tick();
  await flush();
  assert.equal(limitCalls(), 1, "transition to done should refresh quota");
  assert.equal(q.getSnapshot().quotaText, "Daily quota: 8 of 10 downloads left");

  // Transition to failed also triggers quota refresh (multi-account formatting)
  jobs = [{ id: 2, zlib_id: "201", status: "downloading" }];
  await q.refresh();
  limitsResponse = { total_remaining: 15, total_allowed: 20, accounts: [{}, {}] };
  jobs = [{ id: 2, zlib_id: "201", status: "failed", error: "err" }];
  await scheduler.tick();
  await flush();
  assert.equal(limitCalls(), 2, "transition to failed should refresh quota");
  assert.equal(q.getSnapshot().quotaText, "Daily quota: 15 of 20 downloads left across 2 accounts");

  // Dialog open triggers quota refresh once; steady poll while dialog is open does NOT re-fetch quota
  q.setDialogOpen(true);
  await flush();
  assert.equal(limitCalls(), 3, "opening dialog should refresh quota");
  await scheduler.tick();
  await flush();
  assert.equal(limitCalls(), 3, "steady poll while dialog is open should not redundantly refresh quota");
  q.setDialogOpen(false);

  // When canFetchQuota is false, quota is cleared without hitting server
  canQuota = false;
  await q.refreshQuota();
  assert.equal(limitCalls(), 3);
  assert.equal(q.getSnapshot().quotaText, "");
  assert.equal(q.getSnapshot().quota, null);
  assert.equal(q.getSnapshot().quotaLoading, false);
}

// Slice 6: refreshQuota() failure clears stale quotaText & tracks quotaLoading;
// enqueue() returning failed followed by throwing retry still records the failed job
{
  const scheduler = createFakeScheduler();
  let failLimits = false;
  let resolveLimits = null;
  const tQuota = createFakeTransport(({ path }) => {
    if (path === "/api/zlib/limits") {
      if (failLimits) return Promise.reject(new Error("unconfigured"));
      return new Promise((resolve) => { resolveLimits = resolve; });
    }
    return { jobs: [] };
  });
  const qQuota = createDownloadQueue({ transport: tQuota, scheduler });
  assert.equal(qQuota.getSnapshot().quotaLoading, false);

  const pQuota = qQuota.refreshQuota();
  assert.equal(qQuota.getSnapshot().quotaLoading, true);
  resolveLimits({ daily_remaining: 5, daily_allowed: 10 });
  await pQuota;
  assert.equal(qQuota.getSnapshot().quotaLoading, false);
  assert.equal(qQuota.getSnapshot().quotaText, "Daily quota: 5 of 10 downloads left");

  // Subsequent error clears stale quota and quotaText
  failLimits = true;
  await qQuota.refreshQuota();
  assert.equal(qQuota.getSnapshot().quotaLoading, false);
  assert.equal(qQuota.getSnapshot().quota, null);
  assert.equal(qQuota.getSnapshot().quotaText, "");

  // enqueue() returning failed followed by throwing retry still records the failed job in state
  const tRetryErr = createFakeTransport(({ path, method }) => {
    if (method === "POST" && path.endsWith("/queue")) {
      return { id: 77, zlib_id: "500", status: "failed", error: "initial reject" };
    }
    if (method === "POST" && path === "/api/zlib/queue/77/retry") {
      throw new Error("retry network boom");
    }
    return { jobs: [] };
  });
  const qRetryErr = createDownloadQueue({ transport: tRetryErr, scheduler });
  await assert.rejects(
    () => qRetryErr.enqueue({ id: "500", source: "zlibrary", name: "Doomed Book" }),
    /retry network boom/,
  );
  const recorded = qRetryErr.getJob("500");
  assert.ok(recorded, "failed job must still be tracked when auto-retry throws");
  assert.equal(recorded.id, 77);
  assert.equal(recorded.status, "failed");
  assert.equal(recorded.error, "initial reject");
}

// Slice 5: retryJob, removeJob immediate updates, and resetSession stale-response guard
{
  const scheduler = createFakeScheduler();
  let serverJobs = [
    { id: 1, zlib_id: "300", status: "failed", error: "timeout" },
    { id: 2, zlib_id: "301", status: "queued" },
  ];
  let resolveDeferred = null;
  let deferNextQueueGet = false;
  const transport = createFakeTransport(({ path, method }) => {
    if (method === "GET" && path === "/api/zlib/queue") {
      if (deferNextQueueGet) {
        deferNextQueueGet = false;
        return new Promise((resolve) => { resolveDeferred = resolve; });
      }
      return { jobs: serverJobs.map((j) => ({ ...j })) };
    }
    if (method === "POST" && path === "/api/zlib/queue/1/retry") {
      serverJobs = serverJobs.map((j) => (j.id === 1 ? { ...j, status: "queued", error: "" } : j));
      return { ok: true };
    }
    if (method === "DELETE" && path === "/api/zlib/queue/2") {
      serverJobs = serverJobs.filter((j) => j.id !== 2);
      return { ok: true };
    }
    return {};
  });
  const q = createDownloadQueue({ transport, scheduler });
  const seenCounts = [];
  q.subscribe((s) => seenCounts.push(s.activeCount));

  await q.refresh();
  assert.equal(q.getSnapshot().activeCount, 1);

  await q.retryJob(1);
  assert.equal(q.getSnapshot().activeCount, 2);
  assert.equal(q.getJob("300")?.status, "queued");
  assert.equal(q.getJob("300")?.error, "");
  assert.equal(q.getSnapshot().polling, true);

  await q.removeJob(2);
  assert.equal(q.getSnapshot().activeCount, 1);
  assert.equal(q.getJob("301"), null);

  // resetSession clears everything and ignores stale in-flight refresh
  deferNextQueueGet = true;
  const pendingRefresh = q.refresh();
  q.resetSession();
  assert.equal(q.getSnapshot().jobs.length, 0);
  assert.equal(q.getSnapshot().activeCount, 0);
  assert.equal(q.getSnapshot().polling, false);
  assert.equal(scheduler.activeCount, 0);

  resolveDeferred({ jobs: [{ id: 99, zlib_id: "999", status: "downloading" }] });
  await pendingRefresh;
  assert.equal(q.getSnapshot().jobs.length, 0, "stale refresh after resetSession must be ignored");
  assert.equal(q.getSnapshot().polling, false, "stale refresh must not restart polling");
  assert.equal(scheduler.activeCount, 0);
}

// 7. formatQuota includes reset_at, queueMap keys by (source, zlib_id), cancel/clear/retryAllFailed/onJobDone
{
  const qt = formatQuota({
    total_remaining: 3,
    total_allowed: 10,
    accounts: [
      { id: 1, daily_remaining: 0, daily_allowed: 5, reset_at: "2026-06-16 04:30:00" },
      { id: 2, daily_remaining: 3, daily_allowed: 5, reset_at: "2026-06-16 06:00:00" },
    ],
  });
  assert.match(qt, /3 of 10/);
  assert.match(qt, /resets 06-16 04:30 UTC/);

  const calls = [];
  const doneEvents = [];
  let serverJobs = [
    { id: 10, zlib_id: "same-id", source: "zlibrary", title: "ZBook", status: "downloading" },
    { id: 11, zlib_id: "same-id", source: "libgen", title: "LGBook", status: "queued" },
    { id: 12, zlib_id: "f1", source: "zlibrary", title: "Fail1", status: "failed" },
  ];
  const scheduler = createFakeScheduler();
  const transport = createFakeTransport(async ({ path, method }) => {
    calls.push(`${method} ${path}`);
    if (method === "GET" && path === "/api/zlib/queue") return { jobs: serverJobs.map((j) => ({ ...j })) };
    if (method === "POST" && path === "/api/sources/queue/10/cancel") {
      serverJobs = serverJobs.map((j) => (j.id === 10 ? { ...j, status: "canceled" } : j));
      return { ok: true, status: "canceled" };
    }
    if (method === "POST" && path === "/api/sources/queue/retry-failed") {
      serverJobs = serverJobs.map((j) => (j.status === "failed" ? { ...j, status: "queued", error: "" } : j));
      return { ok: true, retried: 1 };
    }
    if (method === "DELETE" && path === "/api/sources/queue?status=canceled") {
      serverJobs = serverJobs.filter((j) => j.status !== "canceled");
      return { ok: true, deleted: 1 };
    }
    return {};
  });
  const q = createDownloadQueue({ transport, scheduler, onJobDone: (j) => doneEvents.push(j) });
  await q.refresh();
  assert.equal(q.getJob("same-id", "zlibrary")?.id, 10);
  assert.equal(q.getJob("same-id", "libgen")?.id, 11);

  await q.cancelJob(10);
  assert.equal(q.getJob("same-id", "zlibrary")?.status, "canceled");
  await q.retryAllFailed();
  assert.equal(q.getJob("f1", "zlibrary")?.status, "queued");
  await q.clearJobs("canceled");
  assert.equal(q.getJob("same-id", "zlibrary"), null);
  assert.equal(q.getJob("same-id", "libgen")?.id, 11);

  // Transition to done triggers onJobDone callback
  serverJobs = serverJobs.map((j) => (j.id === 11 ? { ...j, status: "done", in_library: 1, book_id: 55 } : j));
  await q.refresh();
  assert.equal(doneEvents.length, 1);
  assert.equal(doneEvents[0].id, 11);
}

console.log("download queue tests passed");
