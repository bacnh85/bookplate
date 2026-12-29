#!/usr/bin/env node
// Behavioral tests for web/js/ai_assistant.js — zero DOM, zero deps.
// Drives createAiAssistant() through its public interface with in-memory
// transport, downloadQueue, and storage adapters. Run: node scripts/test_ai_ui.mjs
import assert from "node:assert/strict";
import { createAiAssistant, AI_HISTORY_STORAGE_KEY, AI_HISTORY_LIMIT, AI_SEND_LIMIT } from "../web/js/ai_assistant.js";
import { createDownloadQueue } from "../web/js/download_queue.js";

function makeStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  const ops = [];
  return {
    map,
    ops,
    get: (k) => (map.has(k) ? map.get(k) : null),
    set: (k, v) => { ops.push(["set", k, v]); map.set(k, String(v)); },
    remove: (k) => { ops.push(["remove", k]); map.delete(k); },
  };
}

function makeTransport({ requestImpl, streamImpl } = {}) {
  const requests = [];
  const streams = [];
  const transport = {
    requests,
    streams,
    async request(path, opts = {}) {
      requests.push({ path, method: opts.method || "GET", json: opts.json });
      if (requestImpl) return requestImpl(path, opts);
      return {};
    },
    async *streamSSE(path, opts = {}) {
      streams.push({ path, method: opts.method || "GET", json: opts.json, signal: opts.signal });
      if (streamImpl) {
        yield* streamImpl(path, opts);
        return;
      }
      yield { type: "done", reply: "ok", actions: [] };
    },
  };
  return transport;
}

function makeQueue(enqueueImpl) {
  const calls = [];
  return {
    calls,
    async enqueue(item) {
      calls.push(item);
      if (enqueueImpl) return enqueueImpl(item);
      return { id: 1, status: "queued" };
    },
  };
}

let passed = 0;
async function test(name, fn) {
  await fn();
  console.log(`[PASS] ${name}`);
  passed++;
}

// --- Slice 1: Bounded history persistence, send window, clear & resetSession ---
await test("loads bounded valid history from storage and ignores malformed entries", async () => {
  const seeded = [];
  for (let i = 0; i < 25; i++) seeded.push({ role: i % 2 === 0 ? "user" : "assistant", content: `m${i}` });
  seeded.push({ role: "system", content: "ignored" }, null, { role: "user", content: 123 });
  const storage = makeStorage({ [AI_HISTORY_STORAGE_KEY]: JSON.stringify(seeded) });
  const ai = createAiAssistant({ transport: makeTransport(), downloadQueue: makeQueue(), storage });
  const snap = ai.getSnapshot();

  assert.equal(AI_HISTORY_LIMIT, 20);
  assert.equal(AI_SEND_LIMIT, 16);
  assert.equal(snap.history.length, 20);
  assert.equal(snap.history[0].content, "m5");
  assert.equal(snap.history[19].content, "m24");
  assert.equal(snap.messages.length, 20);
});

await test("sends only the last 16 messages and persists capped 20 on reply", async () => {
  const seeded = Array.from({ length: 19 }, (_, i) => ({
    role: i % 2 === 0 ? "user" : "assistant",
    content: `h${i}`,
  }));
  const storage = makeStorage({ [AI_HISTORY_STORAGE_KEY]: JSON.stringify(seeded) });
  const transport = makeTransport({
    async *streamImpl() { yield { type: "done", reply: "final", actions: [] }; },
  });
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage });

  await ai.send("newest");

  assert.equal(transport.streams.length, 1);
  assert.equal(transport.streams[0].path, "/api/ai/chat/stream");
  assert.equal(transport.streams[0].method, "POST");
  const sent = transport.streams[0].json.messages;
  assert.equal(sent.length, 16);
  assert.equal(sent[0].content, "h4");
  assert.equal(sent[15].content, "newest");

  const stored = JSON.parse(storage.get(AI_HISTORY_STORAGE_KEY));
  assert.equal(stored.length, 20);
  assert.equal(stored[0].content, "h1");
  assert.equal(stored[18].content, "newest");
  assert.equal(stored[19].content, "final");
});

await test("clear() empties state and persists empty history; resetSession() removes storage key", async () => {
  const storage = makeStorage({
    [AI_HISTORY_STORAGE_KEY]: JSON.stringify([{ role: "user", content: "hi" }]),
  });
  const ai = createAiAssistant({ transport: makeTransport(), downloadQueue: makeQueue(), storage });
  ai.clear();
  assert.deepEqual(ai.getSnapshot().history, []);
  assert.deepEqual(ai.getSnapshot().messages, []);
  assert.equal(storage.get(AI_HISTORY_STORAGE_KEY), "[]");

  storage.set(AI_HISTORY_STORAGE_KEY, JSON.stringify([{ role: "user", content: "again" }]));
  ai.resetSession();
  assert.equal(storage.get(AI_HISTORY_STORAGE_KEY), null);
  assert.ok(storage.ops.some(([op, k]) => op === "remove" && k === AI_HISTORY_STORAGE_KEY));
});

// --- Slice 2: SSE streaming lifecycle, abort/stop, error events, generation guard ---
function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

await test("accumulates incremental SSE deltas and finalizes with done reply", async () => {
  const step1 = deferred();
  const step2 = deferred();
  const transport = makeTransport({
    async *streamImpl() {
      yield { type: "delta", delta: "Hel" };
      await step1.promise;
      yield { type: "delta", delta: "lo" };
      await step2.promise;
      yield { type: "done", reply: "Hello!", actions: [] };
    },
  });
  const storage = makeStorage();
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage });
  const snapshots = [];
  ai.subscribe((s) => snapshots.push(s));

  const p = ai.send("hi");
  await new Promise((r) => setTimeout(r, 0));
  let snap = ai.getSnapshot();
  assert.equal(snap.pending, true);
  assert.equal(snap.typing, false);
  assert.equal(snap.messages.length, 2);
  assert.equal(snap.messages[1].content, "Hel");
  assert.equal(snap.messages[1].streaming, true);

  step1.resolve();
  await new Promise((r) => setTimeout(r, 0));
  snap = ai.getSnapshot();
  assert.equal(snap.messages[1].content, "Hello");
  assert.equal(snap.messages[1].streaming, true);

  step2.resolve();
  await p;
  snap = ai.getSnapshot();
  assert.equal(snap.pending, false);
  assert.equal(snap.typing, false);
  assert.equal(snap.messages[1].content, "Hello!");
  assert.equal(snap.messages[1].streaming, false);
  assert.equal(JSON.parse(storage.get(AI_HISTORY_STORAGE_KEY)).at(-1).content, "Hello!");
  assert.ok(snapshots.length >= 4);
});

await test("SSE error event removes partial placeholder and records error without persisting assistant reply", async () => {
  const transport = makeTransport({
    async *streamImpl() {
      yield { type: "delta", delta: "Partial" };
      yield { type: "error", error: "model overloaded" };
    },
  });
  const storage = makeStorage();
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage });
  await ai.send("go");

  const snap = ai.getSnapshot();
  assert.equal(snap.error, "model overloaded");
  assert.equal(snap.messages.length, 1);
  assert.equal(snap.messages[0].role, "user");
  assert.equal(JSON.parse(storage.get(AI_HISTORY_STORAGE_KEY)).length, 1);
});

await test("stop() aborts mid-stream and preserves partial text marked as stopped", async () => {
  const gate = deferred();
  const transport = makeTransport({
    async *streamImpl(_path, { signal }) {
      yield { type: "delta", delta: "Half answer" };
      await new Promise((resolve, reject) => {
        signal.addEventListener("abort", () => {
          const e = new Error("aborted");
          e.name = "AbortError";
          reject(e);
        }, { once: true });
        gate.promise.then(resolve);
      });
      yield { type: "done", reply: "Full answer", actions: [] };
    },
  });
  const storage = makeStorage();
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage });

  const p = ai.send("tell me");
  await new Promise((r) => setTimeout(r, 0));
  ai.stop();
  await p;

  const snap = ai.getSnapshot();
  assert.equal(snap.pending, false);
  assert.equal(snap.error, "");
  assert.equal(snap.messages[1].stopped, true);
  assert.equal(snap.messages[1].streaming, false);
  assert.equal(snap.messages[1].content, "Half answer (stopped)");
  assert.equal(JSON.parse(storage.get(AI_HISTORY_STORAGE_KEY)).at(-1).content, "Half answer (stopped)");
});

await test("stop() before any delta discards empty assistant placeholder", async () => {
  const transport = makeTransport({
    async *streamImpl(_path, { signal }) {
      await new Promise((_resolve, reject) => {
        signal.addEventListener("abort", () => {
          const e = new Error("aborted");
          e.name = "AbortError";
          reject(e);
        }, { once: true });
      });
    },
  });
  const storage = makeStorage();
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage });
  const p = ai.send("wait");
  await new Promise((r) => setTimeout(r, 0));
  ai.stop();
  await p;

  const snap = ai.getSnapshot();
  assert.equal(snap.messages.length, 1);
  assert.equal(snap.error, "");
  assert.equal(snap.pending, false);
});

await test("clear() and resetSession() mid-stream ignore all stale stream events", async () => {
  for (const mode of ["clear", "resetSession"]) {
    const gate = deferred();
    const transport = makeTransport({
      async *streamImpl() {
        yield { type: "delta", delta: "old " };
        await gate.promise;
        yield { type: "delta", delta: "stale" };
        yield { type: "done", reply: "stale done", actions: [{ type: "queue", source: "libgen", id: "1", name: "X" }] };
      },
    });
    const storage = makeStorage();
    const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage });

    const p = ai.send("first");
    await new Promise((r) => setTimeout(r, 0));
    ai[mode]();
    gate.resolve();
    await p;

    const snap = ai.getSnapshot();
    assert.deepEqual(snap.messages, []);
    assert.deepEqual(snap.history, []);
    assert.equal(snap.pending, false);
    assert.equal(snap.error, "");
    if (mode === "resetSession") assert.equal(storage.get(AI_HISTORY_STORAGE_KEY), null);
    else assert.equal(storage.get(AI_HISTORY_STORAGE_KEY), "[]");
  }
});

// --- Slice 3: Action Card — queue, dismiss, unknown types, real Download Queue composition ---
await test("queue card delegates to downloadQueue.enqueue with honest failed state", async () => {
  const queue = makeQueue(async () => ({ status: "failed", id: 9, error: "quota exhausted" }));
  const transport = makeTransport({
    async *streamImpl() {
      yield {
        type: "done",
        reply: "Found it.",
        actions: [
          { type: "queue", source: "zlibrary", id: "42", name: "Book", authors: "A", extension: "epub", size: "2 MB" },
          { type: "unknown_future_card", foo: "bar" },
        ],
      };
    },
  });
  const ai = createAiAssistant({ transport, downloadQueue: queue, storage: makeStorage() });
  await ai.send("find book");

  let card = ai.getSnapshot().messages[1].actions[0];
  assert.equal(ai.getSnapshot().messages[1].actions.length, 1); // unknown filtered
  assert.equal(card.type, "queue");
  assert.equal(card.label, "Book");
  assert.equal(card.subtitle, "A · EPUB · 2 MB");
  assert.equal(card.applyLabel, "Add to queue");
  assert.equal(card.resolved, false);

  await ai.applyAction(card.id);
  card = ai.getSnapshot().messages[1].actions[0];
  assert.equal(queue.calls.length, 1);
  assert.equal(card.status, "warn");
  assert.equal(card.resolved, true);
  assert.ok(!card.detail.includes("Queued ✓"));
  assert.ok(card.detail.includes("quota exhausted"));
});

await test("queue card forwards arbitrary source and enriched metadata through real createDownloadQueue (with retry)", async () => {
  const requests = [];
  const queueTransport = {
    async request(path, opts = {}) {
      requests.push({ path, method: opts.method || "GET", json: opts.json });
      if (path === "/api/sources/libgen/queue") return { status: "failed", id: 9, error: "transient" };
      if (path === "/api/zlib/queue/9/retry") return { status: "queued", id: 9 };
      if (path === "/api/sources/custom/queue") return { status: "queued", id: 10 };
      if (path === "/api/zlib/queue") return { jobs: [] };
      return {};
    },
    async *streamSSE() {
      yield {
        type: "done",
        reply: "Two picks.",
        actions: [
          {
            type: "queue", source: "libgen", id: "md5", name: "Dune",
            isbn: "9780441172719", year: "1965", language: "English",
            publisher: "Ace", description: "Classic",
          },
          { type: "queue", source: "custom", id: "abc", name: "Custom Book" },
        ],
      };
    },
  };
  const noopScheduler = { setInterval: () => 1, clearInterval: () => {} };
  const downloadQueue = createDownloadQueue({ transport: queueTransport, scheduler: noopScheduler });
  const ai = createAiAssistant({ transport: queueTransport, downloadQueue, storage: makeStorage() });
  await ai.send("picks");

  const [libgenCard, customCard] = ai.getSnapshot().messages[1].actions;
  await ai.applyAction(libgenCard.id);
  await ai.applyAction(customCard.id);

  const actions = ai.getSnapshot().messages[1].actions;
  assert.equal(actions[0].status, "done");
  assert.equal(actions[0].resolved, true);
  assert.ok(actions[0].detail.includes("Queued ✓"));
  assert.equal(actions[1].status, "done");
  assert.ok(actions[1].detail.includes("Queued ✓"));

  const libgenReq = requests.find((r) => r.path === "/api/sources/libgen/queue");
  assert.ok(libgenReq);
  assert.equal(libgenReq.json.isbn, "9780441172719");
  assert.equal(libgenReq.json.year, "1965");
  assert.equal(libgenReq.json.language, "English");
  assert.equal(libgenReq.json.publisher, "Ace");
  assert.equal(libgenReq.json.description, "Classic");
  assert.ok(requests.some((r) => r.path === "/api/zlib/queue/9/retry"));
  assert.ok(requests.some((r) => r.path === "/api/sources/custom/queue"));
});

await test("queue card error leaves card retryable and surfaces error message; dismissAction hides card", async () => {
  let attempt = 0;
  const queue = makeQueue(async () => {
    attempt++;
    if (attempt === 1) throw new Error("network blip");
    return { status: "queued", id: 5 };
  });
  const transport = makeTransport({
    async *streamImpl() {
      yield {
        type: "done",
        reply: "Ok",
        actions: [
          { type: "queue", source: "libgen", id: "1", name: "Retry Me" },
          { type: "queue", source: "libgen", id: "2", name: "Dismiss Me" },
        ],
      };
    },
  });
  const ai = createAiAssistant({ transport, downloadQueue: queue, storage: makeStorage() });
  await ai.send("hi");
  const [c1, c2] = ai.getSnapshot().messages[1].actions;

  await ai.applyAction(c1.id);
  let snap = ai.getSnapshot();
  assert.equal(snap.error, "network blip");
  assert.equal(snap.messages[1].actions[0].status, "error");
  assert.equal(snap.messages[1].actions[0].resolved, false);

  await ai.applyAction(c1.id);
  snap = ai.getSnapshot();
  assert.equal(snap.error, "");
  assert.equal(snap.messages[1].actions[0].status, "done");
  assert.equal(snap.messages[1].actions[0].resolved, true);

  ai.dismissAction(c2.id);
  assert.equal(ai.getSnapshot().messages[1].actions[1].dismissed, true);
});

// --- Slice 4: Action Cards — collection_create & collection_add ---
await test("collection_create handles 409 conflict by reusing existing collection id", async () => {
  let refreshed = 0;
  const transport = makeTransport({
    async requestImpl(path, opts = {}) {
      if (path === "/api/collections" && opts.method === "POST") {
        const e = new Error("conflict");
        e.status = 409;
        throw e;
      }
      if (path === "/api/collections" && (!opts.method || opts.method === "GET")) {
        return [{ id: 7, name: "X" }];
      }
      if (path === "/api/collections/7/books") return {};
      return {};
    },
    async *streamImpl() {
      yield { type: "done", reply: "Creating.", actions: [{ type: "collection_create", name: "X", book_ids: [3] }] };
    },
  });
  const ai = createAiAssistant({
    transport,
    downloadQueue: makeQueue(),
    storage: makeStorage(),
    onCollectionsChanged: () => refreshed++,
  });
  await ai.send("make X");
  const card = ai.getSnapshot().messages[1].actions[0];
  await ai.applyAction(card.id);

  assert.equal(transport.requests[1].path, "/api/collections");
  assert.equal(transport.requests[1].method, "GET");
  assert.equal(transport.requests[2].path, "/api/collections/7/books");
  assert.deepEqual(transport.requests[2].json, { book_id: 3 });

  const done = ai.getSnapshot().messages[1].actions[0];
  assert.equal(done.status, "done");
  assert.equal(done.resolved, true);
  assert.equal(done.reused, true);
  assert.ok(done.detail.includes("Added to existing ✓"));
  assert.equal(refreshed, 1);
});

await test("collection_create non-409 error stops cleanly as retryable failure", async () => {
  const transport = makeTransport({
    async requestImpl() {
      const e = new Error("boom");
      e.status = 500;
      throw e;
    },
    async *streamImpl() {
      yield { type: "done", reply: "Creating.", actions: [{ type: "collection_create", name: "Y", book_ids: [] }] };
    },
  });
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage: makeStorage() });
  await ai.send("make Y");
  const card = ai.getSnapshot().messages[1].actions[0];
  await ai.applyAction(card.id);

  assert.equal(transport.requests.length, 1);
  assert.equal(ai.getSnapshot().error, "boom");
  const after = ai.getSnapshot().messages[1].actions[0];
  assert.equal(after.status, "error");
  assert.equal(after.resolved, false);
});

await test("collection_create partial book failure retries ONLY missing books without re-creating collection", async () => {
  let createCalls = 0;
  let failBook2 = true;
  let bookAttempts = [];
  const transport = makeTransport({
    async requestImpl(path, opts = {}) {
      if (path === "/api/collections" && opts.method === "POST") {
        createCalls++;
        return { id: 12 };
      }
      if (path === "/api/collections/12/books") {
        bookAttempts.push(opts.json.book_id);
        if (opts.json.book_id === 2 && failBook2) {
          failBook2 = false;
          throw new Error("not found");
        }
        return {};
      }
      return {};
    },
    async *streamImpl() {
      yield { type: "done", reply: "Go.", actions: [{ type: "collection_create", name: "Sci-Fi", book_ids: [1, 2, 3] }] };
    },
  });
  let refreshed = 0;
  const ai = createAiAssistant({
    transport,
    downloadQueue: makeQueue(),
    storage: makeStorage(),
    onCollectionsChanged: () => refreshed++,
  });
  await ai.send("scifi");
  const card = ai.getSnapshot().messages[1].actions[0];

  await ai.applyAction(card.id);
  let after = ai.getSnapshot().messages[1].actions[0];
  assert.equal(createCalls, 1);
  assert.deepEqual(bookAttempts, [1, 2, 3]);
  assert.equal(after.status, "warn");
  assert.equal(after.resolved, false);
  assert.equal(after.applyLabel, "Retry missing");
  assert.ok(after.detail.includes("1 of 3 couldn't be added"));
  assert.equal(refreshed, 1);

  bookAttempts = [];
  await ai.applyAction(card.id);
  after = ai.getSnapshot().messages[1].actions[0];
  assert.equal(createCalls, 1); // never re-created
  assert.deepEqual(bookAttempts, [2]); // only missing book retried
  assert.equal(after.status, "done");
  assert.equal(after.resolved, true);
  assert.ok(after.detail.includes("Done ✓"));
  assert.equal(refreshed, 2);
});

await test("collection_add retries only failed book IDs", async () => {
  let failBook5 = true;
  const attempts = [];
  const transport = makeTransport({
    async requestImpl(path, opts = {}) {
      if (path === "/api/collections/9/books") {
        attempts.push(opts.json.book_id);
        if (opts.json.book_id === 5 && failBook5) throw new Error("missing");
      }
      return {};
    },
    async *streamImpl() {
      yield { type: "done", reply: "Adding.", actions: [{ type: "collection_add", collection_id: 9, book_ids: [4, 5] }] };
    },
  });
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage: makeStorage() });
  await ai.send("add");
  const card = ai.getSnapshot().messages[1].actions[0];

  await ai.applyAction(card.id);
  let after = ai.getSnapshot().messages[1].actions[0];
  assert.deepEqual(attempts, [4, 5]);
  assert.equal(after.status, "warn");
  assert.equal(after.resolved, false);
  assert.equal(after.applyLabel, "Retry missing");

  failBook5 = false;
  attempts.length = 0;
  await ai.applyAction(card.id);
  after = ai.getSnapshot().messages[1].actions[0];
  assert.deepEqual(attempts, [5]);
  assert.equal(after.status, "done");
  assert.equal(after.resolved, true);
});

// --- Slice 5: Action Cards — remetadata, refetch_cover, update_meta ---
await test("remetadata card POSTs query hint and exposes before→after summary", async () => {
  let shelfRefreshes = 0;
  const transport = makeTransport({
    async requestImpl() {
      return { before: { title: "ebook.pdf" }, after: { title: "Real Book", year: 1999 }, changed: ["title", "year"] };
    },
    async *streamImpl() {
      yield { type: "done", reply: "Fix metadata.", actions: [{ type: "remetadata", book_id: 3, query: "A - Real Book" }] };
    },
  });
  const ai = createAiAssistant({
    transport,
    downloadQueue: makeQueue(),
    storage: makeStorage(),
    onShelfChanged: () => shelfRefreshes++,
  });
  await ai.send("fix #3");
  const card = ai.getSnapshot().messages[1].actions[0];
  assert.equal(card.applyLabel, "Apply");
  assert.ok(card.label.includes('hint: "A - Real Book"'));

  await ai.applyAction(card.id);
  const done = ai.getSnapshot().messages[1].actions[0];
  assert.equal(transport.requests[0].path, "/api/books/3/remetadata");
  assert.equal(transport.requests[0].method, "POST");
  assert.deepEqual(transport.requests[0].json, { query: "A - Real Book" });
  assert.equal(done.status, "done");
  assert.equal(done.resolved, true);
  assert.equal(done.detail, "ebook.pdf → Real Book");
  assert.deepEqual(done.metaResult, { beforeTitle: "ebook.pdf", afterTitle: "Real Book", changedCount: 2 });
  assert.equal(shelfRefreshes, 1);
});

await test("refetch_cover reports honest no-better-cover and updated states", async () => {
  let updated = false;
  let shelfRefreshes = 0;
  const transport = makeTransport({
    async requestImpl() { return { updated }; },
    async *streamImpl() {
      yield {
        type: "done",
        reply: "Covers.",
        actions: [
          { type: "refetch_cover", book_id: 5 },
          { type: "refetch_cover", book_id: 6 },
        ],
      };
    },
  });
  const ai = createAiAssistant({
    transport,
    downloadQueue: makeQueue(),
    storage: makeStorage(),
    onShelfChanged: () => shelfRefreshes++,
  });
  await ai.send("covers");
  const [c1, c2] = ai.getSnapshot().messages[1].actions;
  assert.equal(c1.applyLabel, "Re-fetch");

  await ai.applyAction(c1.id);
  updated = true;
  await ai.applyAction(c2.id);

  const [d1, d2] = ai.getSnapshot().messages[1].actions;
  assert.equal(transport.requests[0].path, "/api/books/5/cover");
  assert.equal(transport.requests[0].method, "POST");
  assert.equal(d1.detail, "No better cover found");
  assert.equal(d1.resolved, true);
  assert.equal(d2.detail, "Cover updated ✓");
  assert.equal(d2.resolved, true);
  assert.equal(shelfRefreshes, 2);
});

await test("update_meta loads current-to-proposed diff before Apply and PATCHes fields", async () => {
  let shelfRefreshes = 0;
  const diffGate = deferred();
  const transport = makeTransport({
    async requestImpl(path, opts = {}) {
      if (path === "/api/books/7" && (!opts.method || opts.method === "GET")) {
        await diffGate.promise;
        return { title: "Old Title", year: 1990 };
      }
      if (path === "/api/books/7" && opts.method === "PATCH") return {};
      return {};
    },
    async *streamImpl() {
      yield {
        type: "done",
        reply: "Proposed.",
        actions: [{ type: "update_meta", book_id: 7, fields: { title: "New Title", year: 1999 } }],
      };
    },
  });
  const ai = createAiAssistant({
    transport,
    downloadQueue: makeQueue(),
    storage: makeStorage(),
    onShelfChanged: () => shelfRefreshes++,
  });
  await ai.send("update #7");
  assert.equal(ai.getSnapshot().messages[1].actions[0].diff, null);

  diffGate.resolve();
  await new Promise((r) => setTimeout(r, 0));
  const preview = ai.getSnapshot().messages[1].actions[0];
  assert.deepEqual(preview.diff, [
    { field: "title", before: "Old Title", after: "New Title", hasBefore: true },
    { field: "year", before: 1990, after: 1999, hasBefore: true },
  ]);

  await ai.applyAction(preview.id);
  const done = ai.getSnapshot().messages[1].actions[0];
  const patchReq = transport.requests.find((r) => r.method === "PATCH");
  assert.ok(patchReq);
  assert.equal(patchReq.path, "/api/books/7");
  assert.deepEqual(patchReq.json, { title: "New Title", year: 1999 });
  assert.equal(done.status, "done");
  assert.equal(done.resolved, true);
  assert.equal(done.detail, "Fields updated ✓");
  assert.equal(shelfRefreshes, 1);
});

await test("update_meta falls back cleanly when diff GET fails", async () => {
  const transport = makeTransport({
    async requestImpl(_path, opts = {}) {
      if (!opts.method || opts.method === "GET") throw new Error("offline");
      return {};
    },
    async *streamImpl() {
      yield {
        type: "done",
        reply: "Proposed.",
        actions: [{ type: "update_meta", book_id: 8, fields: { author: "Frank Herbert" } }],
      };
    },
  });
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage: makeStorage() });
  await ai.send("update #8");
  await new Promise((r) => setTimeout(r, 0));

  const preview = ai.getSnapshot().messages[1].actions[0];
  assert.deepEqual(preview.diff, [
    { field: "author", before: null, after: "Frank Herbert", hasBefore: false },
  ]);
});

// --- Slice 6: sessionGen vs streamGen regression tests & URL encoding ---
await test("sending a new chat message mid-applyAction still finishes, clears busy, marks resolved, and invokes refresh callbacks", async () => {
  const applyGate = deferred();
  let shelfRefreshes = 0;
  let streamCall = 0;
  const transport = makeTransport({
    async requestImpl(path, opts = {}) {
      if (path === "/api/books/10/remetadata" && opts.method === "POST") {
        await applyGate.promise;
        return { before: { title: "Old" }, after: { title: "New" }, changed: ["title"] };
      }
      return {};
    },
    async *streamImpl() {
      streamCall++;
      if (streamCall === 1) {
        yield { type: "done", reply: "Fix it?", actions: [{ type: "remetadata", book_id: 10, query: "" }] };
      } else {
        yield { type: "done", reply: "Second reply", actions: [] };
      }
    },
  });
  const ai = createAiAssistant({
    transport,
    downloadQueue: makeQueue(),
    storage: makeStorage(),
    onShelfChanged: () => shelfRefreshes++,
  });

  await ai.send("first");
  const card = ai.getSnapshot().messages[1].actions[0];
  const applyPromise = ai.applyAction(card.id);
  assert.equal(ai.getSnapshot().messages[1].actions[0].busy, true);

  await ai.send("follow-up while applying");
  assert.equal(ai.getSnapshot().messages.length, 4);

  applyGate.resolve();
  await applyPromise;

  const updatedCard = ai.getSnapshot().messages[1].actions[0];
  assert.equal(updatedCard.busy, false);
  assert.equal(updatedCard.resolved, true);
  assert.equal(updatedCard.status, "done");
  assert.equal(updatedCard.detail, "Old → New");
  assert.equal(shelfRefreshes, 1);
});

await test("sending a new chat message mid-update_meta diff fetch still populates diff", async () => {
  const diffGate = deferred();
  let streamCall = 0;
  const transport = makeTransport({
    async requestImpl(path, opts = {}) {
      if (path === "/api/books/11" && (!opts.method || opts.method === "GET")) {
        await diffGate.promise;
        return { title: "Before Title" };
      }
      return {};
    },
    async *streamImpl() {
      streamCall++;
      if (streamCall === 1) {
        yield { type: "done", reply: "Check diff", actions: [{ type: "update_meta", book_id: 11, fields: { title: "After Title" } }] };
      } else {
        yield { type: "done", reply: "Another answer", actions: [] };
      }
    },
  });
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage: makeStorage() });

  await ai.send("first");
  assert.equal(ai.getSnapshot().messages[1].actions[0].diff, null);

  await ai.send("second while diff loads");
  diffGate.resolve();
  await new Promise((r) => setTimeout(r, 0));

  const card = ai.getSnapshot().messages[1].actions[0];
  assert.deepEqual(card.diff, [
    { field: "title", before: "Before Title", after: "After Title", hasBefore: true },
  ]);
});

await test("clear() and resetSession() mid-applyAction and mid-update_meta diff ignore stale completions", async () => {
  for (const mode of ["clear", "resetSession"]) {
    const diffGate = deferred();
    const applyGate = deferred();
    let shelfRefreshes = 0;
    const notifications = [];
    const transport = makeTransport({
      async requestImpl(path, opts = {}) {
        if (path === "/api/books/12" && (!opts.method || opts.method === "GET")) {
          await diffGate.promise;
          return { title: "Stale Before" };
        }
        if (path === "/api/books/13/cover" && opts.method === "POST") {
          await applyGate.promise;
          return { updated: true };
        }
        return {};
      },
      async *streamImpl() {
        yield {
          type: "done",
          reply: "Actions",
          actions: [
            { type: "update_meta", book_id: 12, fields: { title: "Stale After" } },
            { type: "refetch_cover", book_id: 13 },
          ],
        };
      },
    });
    const ai = createAiAssistant({
      transport,
      downloadQueue: makeQueue(),
      storage: makeStorage(),
      onShelfChanged: () => shelfRefreshes++,
    });
    await ai.send("go");
    const coverCard = ai.getSnapshot().messages[1].actions[1];
    const applyPromise = ai.applyAction(coverCard.id);

    ai.subscribe((s) => notifications.push(s));
    ai[mode]();
    const countAfterReset = notifications.length;

    diffGate.resolve();
    applyGate.resolve();
    await applyPromise;
    await new Promise((r) => setTimeout(r, 0));

    assert.equal(shelfRefreshes, 0, `${mode} must suppress stale shelf refresh`);
    assert.equal(notifications.length, countAfterReset, `${mode} must suppress stale notifications`);
    assert.deepEqual(ai.getSnapshot().messages, []);
    assert.equal(ai.getSnapshot().error, "");
  }
});

await test("book endpoints encode book_id with encodeURIComponent", async () => {
  const seen = [];
  const transport = makeTransport({
    async requestImpl(path, opts = {}) {
      seen.push({ method: opts.method || "GET", path });
      return { before: { title: "A" }, after: { title: "A" }, changed: [], updated: false };
    },
    async *streamImpl() {
      yield {
        type: "done",
        reply: "Special ids",
        actions: [
          { type: "update_meta", book_id: "12/3?x=1", fields: { title: "T" } },
          { type: "remetadata", book_id: "a b", query: "" },
          { type: "refetch_cover", book_id: "c#d" },
        ],
      };
    },
  });
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage: makeStorage() });
  await ai.send("encode");
  const cards = ai.getSnapshot().messages[1].actions;
  for (const c of cards) await ai.applyAction(c.id);
  await new Promise((r) => setTimeout(r, 0));

  assert.ok(seen.some((r) => r.method === "GET" && r.path === "/api/books/12%2F3%3Fx%3D1"));
  assert.ok(seen.some((r) => r.method === "PATCH" && r.path === "/api/books/12%2F3%3Fx%3D1"));
  assert.ok(seen.some((r) => r.method === "POST" && r.path === "/api/books/a%20b/remetadata"));
  assert.ok(seen.some((r) => r.method === "POST" && r.path === "/api/books/c%23d/cover"));
});

// --- Slice 7: Expanded Action Cards, applyAll, toolStatus, persisted cards, retry ---
await test("journal_update, wishlist_add, collection_remove, and series update_meta cards execute against public APIs", async () => {
  const seen = [];
  let shelfChanges = 0;
  let collChanges = 0;
  let wishChanges = 0;
  let firstRemoveFail = true;
  const transport = makeTransport({
    async requestImpl(path, opts = {}) {
      seen.push({ method: opts.method || "GET", path, json: opts.json });
      if (path === "/api/books/7" && (!opts.method || opts.method === "GET")) {
        return { series: "Old", series_index: 1 };
      }
      if (path === "/api/collections/5/books/20" && opts.method === "DELETE" && firstRemoveFail) {
        firstRemoveFail = false;
        throw new Error("temporary failure");
      }
      return { ok: true };
    },
    async *streamImpl() {
      yield {
        type: "done",
        reply: "Proposals ready.",
        actions: [
          { type: "journal_update", book_id: 7, status: "read", rating: 4.5, tags: "sci-fi, fav" },
          { type: "wishlist_add", title: "Dune Messiah", authors: "Frank Herbert", series: "Dune", series_index: 2, notes: "next" },
          { type: "collection_remove", collection_id: 5, book_ids: [10, 20] },
          { type: "update_meta", book_id: 7, fields: { series: "Dune Saga", series_index: 1.5 } },
          { type: "queue", source: "libgen", id: "lg-1", name: "Already Owned", in_library: true, book_id: 42 },
        ],
      };
    },
  });
  const ai = createAiAssistant({
    transport,
    downloadQueue: makeQueue(),
    storage: makeStorage(),
    onShelfChanged: () => shelfChanges++,
    onCollectionsChanged: () => collChanges++,
    onWishlistChanged: () => wishChanges++,
  });
  await ai.send("update everything");
  await new Promise((r) => setTimeout(r, 0));

  const cards = ai.getSnapshot().messages[1].actions;
  assert.equal(cards.length, 5);
  assert.equal(cards[4].source, "libgen");
  assert.equal(cards[4].inLibrary, true);
  assert.equal(cards[4].bookId, 42);
  assert.deepEqual(cards[3].diff, [
    { field: "series", before: "Old", after: "Dune Saga", hasBefore: true },
    { field: "series_index", before: 1, after: 1.5, hasBefore: true },
  ]);

  await ai.applyAction(cards[0].id);
  await ai.applyAction(cards[1].id);
  await ai.applyAction(cards[2].id);
  await ai.applyAction(cards[3].id);

  assert.ok(seen.some((r) => r.method === "PUT" && r.path === "/api/books/7/meta" && r.json.status === "read" && r.json.rating === 4.5 && r.json.tags === "sci-fi, fav"));
  assert.ok(seen.some((r) => r.method === "POST" && r.path === "/api/wishlist" && r.json.title === "Dune Messiah" && r.json.series_index === 2 && r.json.source === "ai"));
  assert.ok(seen.some((r) => r.method === "PATCH" && r.path === "/api/books/7" && r.json.series === "Dune Saga" && r.json.series_index === 1.5));

  // collection_remove partially failed on book 20 -> retry only retries book 20
  let snap = ai.getSnapshot();
  assert.equal(snap.messages[1].actions[2].status, "warn");
  assert.equal(snap.messages[1].actions[2].resolved, false);
  await ai.applyAction(cards[2].id);
  snap = ai.getSnapshot();
  assert.equal(snap.messages[1].actions[2].status, "done");
  assert.equal(snap.messages[1].actions[2].resolved, true);
  assert.equal(shelfChanges, 2);
  assert.equal(collChanges, 2);
  assert.equal(wishChanges, 1);
});

await test("applyAll runs every unresolved, non-dismissed card in a message", async () => {
  const queue = makeQueue();
  const transport = makeTransport({
    async *streamImpl() {
      yield {
        type: "done",
        reply: "Batch.",
        actions: [
          { type: "queue", source: "libgen", id: "1", name: "One" },
          { type: "queue", source: "libgen", id: "2", name: "Two" },
          { type: "wishlist_add", title: "Three" },
        ],
      };
    },
  });
  const ai = createAiAssistant({ transport, downloadQueue: queue, storage: makeStorage() });
  await ai.send("batch");
  const msg = ai.getSnapshot().messages[1];
  ai.dismissAction(msg.actions[1].id);
  await ai.applyAll(msg.id);

  const after = ai.getSnapshot().messages[1].actions;
  assert.equal(after[0].resolved, true);
  assert.equal(after[1].dismissed, true);
  assert.equal(after[1].resolved, false);
  assert.equal(after[2].resolved, true);
  assert.deepEqual(queue.calls.map((c) => c.id), ["1"]);
});

await test("streaming tool events expose live toolStatus and clear on delta/done", async () => {
  const gate1 = deferred();
  const gate2 = deferred();
  const transport = makeTransport({
    async *streamImpl() {
      yield { type: "tool", tool: "search_store", status: "Searching LibGen…", query: "dune" };
      await gate1.promise;
      yield { type: "delta", delta: "Found " };
      await gate2.promise;
      yield { type: "done", reply: "Found it.", actions: [] };
    },
  });
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage: makeStorage() });
  const p = ai.send("find dune");
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(ai.getSnapshot().toolStatus, "Searching LibGen…");

  gate1.resolve();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(ai.getSnapshot().toolStatus, "");

  gate2.resolve();
  await p;
  assert.equal(ai.getSnapshot().toolStatus, "");
});

await test("action cards persist across reload while outbound chat payload stays clean", async () => {
  const storage = makeStorage();
  const queue = makeQueue();
  const transport1 = makeTransport({
    async *streamImpl() {
      yield {
        type: "done",
        reply: "Here are two.",
        actions: [
          { type: "queue", source: "libgen", id: "10", name: "Keep Unapplied" },
          { type: "queue", source: "libgen", id: "11", name: "Apply Me" },
          { type: "queue", source: "libgen", id: "12", name: "Dismiss Me" },
        ],
      };
    },
  });
  const ai1 = createAiAssistant({ transport: transport1, downloadQueue: queue, storage });
  await ai1.send("two books");
  const cards1 = ai1.getSnapshot().messages[1].actions;
  await ai1.applyAction(cards1[1].id);
  ai1.dismissAction(cards1[2].id);

  // Reload a fresh instance from the same storage
  const transport2 = makeTransport({
    async *streamImpl() {
      yield { type: "done", reply: "Follow up.", actions: [] };
    },
  });
  const ai2 = createAiAssistant({ transport: transport2, downloadQueue: queue, storage });
  const reloadedCards = ai2.getSnapshot().messages[1].actions;
  assert.equal(reloadedCards.length, 3);
  assert.equal(reloadedCards[0].resolved, false);
  assert.equal(reloadedCards[0].dismissed, false);
  assert.equal(reloadedCards[1].resolved, true);
  assert.equal(reloadedCards[1].status, "done");
  assert.equal(reloadedCards[2].dismissed, true);

  // Outbound payload sends only {role, content}
  await ai2.send("follow up");
  assert.deepEqual(
    transport2.streams[0].json.messages.map((m) => Object.keys(m).sort()),
    [["content", "role"], ["content", "role"], ["content", "role"]],
  );
});

await test("retry() replays failed prompt without duplicating user message", async () => {
  let attempt = 0;
  const transport = makeTransport({
    async *streamImpl() {
      attempt++;
      if (attempt === 1) {
        yield { type: "error", error: "network blip" };
        return;
      }
      yield { type: "done", reply: "Recovered!", actions: [] };
    },
  });
  const storage = makeStorage();
  const ai = createAiAssistant({ transport, downloadQueue: makeQueue(), storage });
  await ai.send("hello");
  let snap = ai.getSnapshot();
  assert.equal(snap.error, "network blip");
  assert.equal(snap.canRetry, true);
  assert.equal(snap.messages.length, 1);

  await ai.retry();
  snap = ai.getSnapshot();
  assert.equal(snap.error, "");
  assert.equal(snap.canRetry, false);
  assert.equal(snap.messages.length, 2);
  assert.equal(snap.messages[0].content, "hello");
  assert.equal(snap.messages[1].content, "Recovered!");
  assert.equal(transport.streams.length, 2);
  assert.equal(transport.streams[1].json.messages.length, 1);
});

console.log(`${passed} AI assistant tests passed`);
