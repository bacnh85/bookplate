import assert from "node:assert/strict";
import {
  API_CACHE_NAME,
  OUTBOX_DB_NAME,
  offlineFileUrl,
  clearOfflineApiCache,
  createOfflineBookCache,
  createOfflineOutbox,
  generateClientId,
  isTransientError,
  tempAnnotationId,
} from "../web/js/offline_book_cache.js";

function makeMemoryCaches() {
  const stores = new Map();
  const deletedNames = [];

  function ensureStore(name) {
    if (!stores.has(name)) stores.set(name, new Map());
    return stores.get(name);
  }

  const cachesImpl = {
    stores,
    deletedNames,
    async open(name) {
      const store = ensureStore(name);
      return {
        async keys() {
          return [...store.keys()].map((url) => new Request(url));
        },
        async put(req, res) {
          const key = typeof req === "string" ? new URL(req, "https://bookplate.test").toString() : req.url;
          store.set(key, res);
        },
        async delete(req) {
          const key = typeof req === "string" ? new URL(req, "https://bookplate.test").toString() : req.url;
          return store.delete(key);
        },
      };
    },
    async delete(name) {
      deletedNames.push(name);
      return stores.delete(name);
    },
  };

  return {
    cachesImpl,
    storeKeys(name = API_CACHE_NAME) {
      const store = stores.get(name);
      if (!store) return [];
      return [...store.keys()].map((u) => {
        const parsed = new URL(u);
        return parsed.pathname + parsed.search;
      }).sort();
    },
  };
}

// 1. Constants and offlineFileUrl
{
  assert.equal(API_CACHE_NAME, "bookplate-api-v1");
  assert.equal(offlineFileUrl({ id: 7, ext: "epub" }), "/api/books/7/file");
  assert.equal(offlineFileUrl({ id: 7, ext: "cbz" }), "/api/books/7/file");
  assert.equal(offlineFileUrl({ id: 7, ext: "pdf" }), "/api/books/7/file?reader=1");
}

// 2. isSupported reflects CacheStorage availability
{
  const { cachesImpl } = makeMemoryCaches();
  assert.equal(createOfflineBookCache({ cachesImpl: null }).isSupported(), false);
  assert.equal(createOfflineBookCache({ cachesImpl: {} }).isSupported(), false);
  assert.equal(createOfflineBookCache({ cachesImpl }).isSupported(), true);
}

// 3. saveBook caches file, metadata, AND annotations (including Book Club ?include_shared=1) for PDF and EPUB books
{
  const mem = makeMemoryCaches();
  const fetchCalls = [];
  const fetchImpl = async (url, init) => {
    fetchCalls.push({ url, init });
    return new Response("ok", { status: 200 });
  };
  const cache = createOfflineBookCache({ cachesImpl: mem.cachesImpl, fetchImpl });

  await cache.saveBook({ id: 11, ext: "epub", title: "Dune" });
  assert.deepEqual(mem.storeKeys(), [
    "/api/books/11",
    "/api/books/11/annotations",
    "/api/books/11/annotations?include_shared=1",
    "/api/books/11/file",
  ]);

  await cache.saveBook({ id: 22, ext: "pdf", title: "Paper", cover_ext: "jpg", cover_v: 3 });
  assert.deepEqual(mem.storeKeys(), [
    "/api/books/11",
    "/api/books/11/annotations",
    "/api/books/11/annotations?include_shared=1",
    "/api/books/11/file",
    "/api/books/22",
    "/api/books/22/annotations",
    "/api/books/22/annotations?include_shared=1",
    "/api/books/22/cover?v=3",
    "/api/books/22/file?reader=1",
  ]);

  assert.ok(fetchCalls.every((c) => c.init?.credentials === "same-origin"));
  const ids = await cache.listBookIds();
  assert.deepEqual([...ids].sort((a, b) => a - b), [11, 22]);
}

// 4. saveBook rejects on non-200 file/meta, tolerates failed annotations fetch
{
  const mem = makeMemoryCaches();
  const cacheBadFile = createOfflineBookCache({
    cachesImpl: mem.cachesImpl,
    fetchImpl: async (url) => new Response("", { status: url.endsWith("/file") ? 404 : 200 }),
  });
  await assert.rejects(() => cacheBadFile.saveBook({ id: 33, ext: "epub" }), /HTTP 404/);
  assert.deepEqual(mem.storeKeys(), []);

  const cacheBadMeta = createOfflineBookCache({
    cachesImpl: mem.cachesImpl,
    fetchImpl: async (url) => new Response("", { status: url === "/api/books/34" ? 500 : 200 }),
  });
  await assert.rejects(() => cacheBadMeta.saveBook({ id: 34, ext: "epub" }), /HTTP 500/);
  assert.deepEqual(mem.storeKeys(), []);

  const cacheAnnoDown = createOfflineBookCache({
    cachesImpl: mem.cachesImpl,
    fetchImpl: async (url) => {
      if (url.includes("/annotations")) throw new TypeError("offline");
      return new Response("ok", { status: 200 });
    },
  });
  await cacheAnnoDown.saveBook({ id: 35, ext: "pdf" });
  assert.deepEqual(mem.storeKeys(), [
    "/api/books/35",
    "/api/books/35/file?reader=1",
  ]);

  // If only base annotations succeed and ?include_shared=1 fails, keep base annotations
  const cacheSharedDown = createOfflineBookCache({
    cachesImpl: mem.cachesImpl,
    fetchImpl: async (url) => {
      if (url.includes("include_shared=1")) throw new TypeError("offline");
      return new Response("ok", { status: 200 });
    },
  });
  await cacheSharedDown.saveBook({ id: 36, ext: "epub" });
  assert.deepEqual(
    mem.storeKeys().filter((k) => k.startsWith("/api/books/36")),
    ["/api/books/36", "/api/books/36/annotations", "/api/books/36/file"],
  );
}

// 5. clearBook removes file, ?reader=1, metadata, annotations (base + shared), and cover only for that book
{
  const mem = makeMemoryCaches();
  const cache = createOfflineBookCache({
    cachesImpl: mem.cachesImpl,
    fetchImpl: async () => new Response("ok", { status: 200 }),
  });
  await cache.saveBook({ id: 1, ext: "epub" });
  await cache.saveBook({ id: 2, ext: "pdf", cover_ext: "png", cover_v: 5 });

  await cache.clearBook(2);
  assert.deepEqual(mem.storeKeys(), [
    "/api/books/1",
    "/api/books/1/annotations",
    "/api/books/1/annotations?include_shared=1",
    "/api/books/1/file",
  ]);
  assert.deepEqual([...(await cache.listBookIds())], [1]);
}

// 6. clearOfflineApiCache and cache.clearApiCache delete API_CACHE_NAME and notify SW
{
  const mem = makeMemoryCaches();
  const messages = [];
  const swController = { postMessage: (msg) => messages.push(msg) };
  const cache = createOfflineBookCache({
    cachesImpl: mem.cachesImpl,
    fetchImpl: async () => new Response("ok", { status: 200 }),
    swController,
  });

  await cache.saveBook({ id: 1, ext: "epub" });
  await cache.clearApiCache();
  assert.deepEqual(mem.cachesImpl.deletedNames, [API_CACHE_NAME]);
  assert.deepEqual(mem.storeKeys(), []);
  assert.deepEqual(messages, [{ type: "CLEAR_API_CACHE" }]);

  // Tolerates throwing/missing caches and SW controller
  await clearOfflineApiCache({
    cachesImpl: { async delete() { throw new Error("blocked"); } },
    swController: { postMessage() { throw new Error("detached"); } },
  });
  await clearOfflineApiCache({ cachesImpl: null, swController: null });
}

// 7. listBookIds ignores non-book-file entries and handles unsupported CacheStorage
{
  assert.deepEqual([...(await createOfflineBookCache({ cachesImpl: null }).listBookIds())], []);
  const mem = makeMemoryCaches();
  const c = await mem.cachesImpl.open(API_CACHE_NAME);
  await c.put("/api/books", new Response("[]"));
  await c.put("/api/books/99", new Response("{}"));
  await c.put("/api/books/99/annotations", new Response("[]"));
  await c.put("/api/books/99/cover", new Response("img"));
  await c.put("/api/books/123/file?reader=1", new Response("pdf"));
  const cache = createOfflineBookCache({ cachesImpl: mem.cachesImpl });
  assert.deepEqual([...(await cache.listBookIds())], [123]);
}

// 8. saveBook rolls back fileUrl when caching metadata throws (no orphaned offline file)
{
  const mem = makeMemoryCaches();
  const baseOpen = mem.cachesImpl.open.bind(mem.cachesImpl);
  const failingMetaCaches = {
    ...mem.cachesImpl,
    async open(name) {
      const store = await baseOpen(name);
      return {
        ...store,
        async put(req, res) {
          const url = typeof req === "string" ? req : req?.url;
          if (url === "/api/books/77" || url === "/api/books/78") {
            throw new Error("QuotaExceededError");
          }
          return store.put(req, res);
        },
      };
    },
  };
  const cache = createOfflineBookCache({
    cachesImpl: failingMetaCaches,
    fetchImpl: async () => new Response("ok", { status: 200 }),
  });

  await assert.rejects(() => cache.saveBook({ id: 77, ext: "epub" }), /QuotaExceededError/);
  await assert.rejects(() => cache.saveBook({ id: 78, ext: "pdf" }), /QuotaExceededError/);
  assert.deepEqual(mem.storeKeys(), []);
  assert.deepEqual([...(await cache.listBookIds())], []);
}

// 9. listBookIds ignores malformed cache keys without discarding valid book IDs
{
  const malformedCaches = {
    async open() {
      return {
        async keys() {
          return [
            "http://[invalid-url",
            { url: "https://bookplate.test/api/books/41/file" },
            { url: "http://exa[mple/api/books/99/file" },
            "https://bookplate.test/api/books/42/file?reader=1",
          ];
        },
      };
    },
  };
  const cache = createOfflineBookCache({ cachesImpl: malformedCaches });
  assert.deepEqual([...(await cache.listBookIds())].sort((a, b) => a - b), [41, 42]);
}

// 10. Offline Outbox — fake IndexedDB adapter, coalescing, overlay, drain, concurrency, retry
function makeFakeIndexedDB() {
  const databases = new Map();
  function makeReq(executor) {
    const req = { result: undefined, error: null, onsuccess: null, onerror: null, onupgradeneeded: null };
    queueMicrotask(() => {
      try {
        executor(req);
      } catch (err) {
        req.error = err;
        req.onerror?.({ target: req });
      }
    });
    return req;
  }
  return {
    databases,
    open(name) {
      return makeReq((req) => {
        let stores = databases.get(name);
        const isNew = !stores;
        if (isNew) {
          stores = new Map();
          databases.set(name, stores);
        }
        const db = {
          objectStoreNames: { contains: (s) => stores.has(s) },
          createObjectStore(s) {
            stores.set(s, new Map());
          },
          transaction(s) {
            const storeMap = stores.get(s);
            const tx = {
              oncomplete: null,
              onerror: null,
              objectStore() {
                return {
                  getAll() {
                    return makeReq((r) => {
                      r.result = [...storeMap.values()].map((v) => structuredClone(v));
                      r.onsuccess?.({ target: r });
                      finishLater();
                    });
                  },
                  put(val) {
                    return makeReq((r) => {
                      storeMap.set(val.key, structuredClone(val));
                      r.result = val.key;
                      r.onsuccess?.({ target: r });
                      finishLater();
                    });
                  },
                  delete(key) {
                    return makeReq((r) => {
                      storeMap.delete(key);
                      r.result = undefined;
                      r.onsuccess?.({ target: r });
                      finishLater();
                    });
                  },
                  clear() {
                    return makeReq((r) => {
                      storeMap.clear();
                      r.result = undefined;
                      r.onsuccess?.({ target: r });
                      finishLater();
                    });
                  },
                };
              },
            };
            const finishLater = () => queueMicrotask(() => tx.oncomplete?.());
            return tx;
          },
        };
        req.result = db;
        if (isNew && req.onupgradeneeded) req.onupgradeneeded({ target: req });
        req.onsuccess?.({ target: req });
      });
    },
  };
}

{
  assert.equal(OUTBOX_DB_NAME, "bookplate-outbox-v1");
  const cid = generateClientId();
  assert.ok(typeof cid === "string" && cid.length >= 8);
  assert.notEqual(generateClientId(), cid);

  const idb = makeFakeIndexedDB();
  const outbox = createOfflineOutbox({ indexedDBImpl: idb });

  // Coalesce create + update on an offline-created annotation
  const c1 = "cid-highlight-1";
  await outbox.enqueue({
    op: "annotation_create",
    bookId: 5,
    clientId: c1,
    clientTs: "2026-04-01T10:00:00.000Z",
    payload: { cfi: "epubcfi(/6/2)", text: "Hello", note: "", color: "yellow", kind: "highlight", shared: false, tags: "" },
  });
  await outbox.enqueue({
    op: "annotation_update",
    bookId: 5,
    annotationId: null,
    clientId: c1,
    clientTs: "2026-04-01T10:01:00.000Z",
    patch: { note: "Updated note", color: "green", tags: "idea" },
  });
  let items = await outbox.list();
  assert.equal(items.length, 1);
  assert.equal(items[0].payload.note, "Updated note");
  assert.equal(items[0].payload.color, "green");
  assert.equal(items[0].clientTs, "2026-04-01T10:01:00.000Z");

  // Create + delete offline cancels out cleanly
  const c2 = "cid-temp-del";
  await outbox.enqueue({
    op: "annotation_create",
    bookId: 5,
    clientId: c2,
    clientTs: "2026-04-01T10:02:00.000Z",
    payload: { cfi: "epubcfi(/6/4)", kind: "bookmark" },
  });
  await outbox.enqueue({
    op: "annotation_delete",
    bookId: 5,
    annotationId: null,
    clientId: c2,
    clientTs: "2026-04-01T10:02:30.000Z",
  });
  items = await outbox.list();
  assert.equal(items.length, 1);

  // Server annotation update coalesces, then delete replaces update
  await outbox.enqueue({
    op: "annotation_update",
    bookId: 5,
    annotationId: 42,
    clientTs: "2026-04-01T10:03:00.000Z",
    patch: { note: "First" },
  });
  await outbox.enqueue({
    op: "annotation_update",
    bookId: 5,
    annotationId: 42,
    clientTs: "2026-04-01T10:04:00.000Z",
    patch: { note: "Second", color: "blue" },
  });
  await outbox.enqueue({
    op: "annotation_delete",
    bookId: 5,
    annotationId: 43,
    clientTs: "2026-04-01T10:04:30.000Z",
  });

  // Progress coalescing keeps newest position and accumulates sessionMinutes
  await outbox.enqueue({
    op: "progress",
    bookId: 5,
    cfi: "epubcfi(/6/8)",
    pct: 30,
    clientTs: "2026-04-01T10:05:00.000Z",
    sessionMinutes: 4.5,
  });
  await outbox.enqueue({
    op: "progress",
    bookId: 5,
    cfi: "epubcfi(/6/10)",
    pct: 45,
    clientTs: "2026-04-01T10:12:00.000Z",
    sessionMinutes: 7.0,
  });

  // Overlay onto cached annotations for offline reload
  const overlaid = await outbox.applyPendingAnnotations(5, [
    { id: 42, book_id: 5, cfi: "cfi-42", note: "Old", color: "yellow", kind: "highlight", is_own: true },
    { id: 43, book_id: 5, cfi: "cfi-43", note: "Bye", color: "red", kind: "highlight", is_own: true },
  ]);
  assert.equal(overlaid.length, 2);
  assert.equal(overlaid.find((a) => a.id === 42).note, "Second");
  assert.equal(overlaid.find((a) => a.id === 42).color, "blue");
  assert.ok(!overlaid.some((a) => a.id === 43));
  assert.ok(overlaid.some((a) => a._clientId === c1 && a.note === "Updated note"));

  // Drain sends client_id, client_ts, session_minutes and persists cleanly
  const sent = [];
  const transport = {
    async request(url, opts) {
      sent.push({ url, method: opts.method, json: opts.json });
      if (url.endsWith("/annotations") && opts.method === "POST") {
        return { id: 901, ...opts.json };
      }
      return { ok: true, updated_at: "2026-04-01 10:12:00" };
    },
  };
  const [res1, res2] = await Promise.all([outbox.drain({ transport }), outbox.drain({ transport })]);
  assert.equal(res1.synced, 4);
  assert.equal(res1.remaining, 0);
  assert.equal(res2.synced, 4, "concurrent drain shares single in-flight promise");
  assert.equal(await outbox.pendingCount(), 0);
  assert.equal(sent.length, 4);
  assert.equal(sent[0].url, "/api/books/5/annotations");
  assert.equal(sent[0].json.client_id, c1);
  assert.equal(sent[0].json.client_ts, "2026-04-01T10:01:00.000Z");
  assert.equal(sent[1].url, "/api/annotations/42");
  assert.equal(sent[1].method, "PATCH");
  assert.equal(sent[1].json.client_ts, "2026-04-01T10:04:00.000Z");
  assert.equal(sent[2].url, "/api/annotations/43?client_ts=2026-04-01T10%3A04%3A30.000Z");
  assert.equal(sent[2].method, "DELETE");
  assert.equal(sent[3].url, "/api/books/5/progress");
  assert.equal(sent[3].method, "PUT");
  assert.equal(sent[3].json.pct, 45);
  assert.equal(sent[3].json.session_minutes, 11.5);
  assert.equal(sent[3].json.client_ts, "2026-04-01T10:12:00.000Z");
}

// 11. Outbox drain stops on network error / 5xx / 401 and drops permanent 4xx
{
  const outbox = createOfflineOutbox({ indexedDBImpl: null });
  await outbox.enqueue({
    op: "annotation_delete",
    bookId: 1,
    annotationId: 777,
    clientTs: "2026-04-01T11:00:00.000Z",
  });
  await outbox.enqueue({
    op: "progress",
    bookId: 1,
    cfi: "c1",
    pct: 20,
    clientTs: "2026-04-01T11:01:00.000Z",
    sessionMinutes: 3,
  });
  let calls = 0;
  const res = await outbox.drain({
    transport: {
      async request(url) {
        calls++;
        if (url.includes("/annotations/777")) {
          throw Object.assign(new Error("not found"), { status: 404 });
        }
        throw new TypeError("offline");
      },
    },
  });
  assert.equal(calls, 2);
  assert.equal(res.synced, 0);
  assert.equal(res.stopped, true);
  assert.equal(res.remaining, 1, "404 delete dropped, failed progress kept");
  const left = await outbox.list();
  assert.equal(left[0].op, "progress");
  assert.equal(left[0].sessionMinutes, 3);
}

// 12. Folding an older annotation_update into pending annotation_create must not overwrite newer fields
{
  const outbox = createOfflineOutbox({ indexedDBImpl: null });
  const cid = await outbox.enqueue({
    op: "annotation_create",
    bookId: 9,
    clientId: "cid-newer",
    clientTs: "2026-04-01T12:05:00.000Z",
    payload: { cfi: "c1", text: "quote", note: "newer note", color: "green", tags: "fresh" },
  });
  await outbox.enqueue({
    op: "annotation_update",
    bookId: 9,
    clientId: cid,
    clientTs: "2026-04-01T12:01:00.000Z",
    patch: { note: "stale note", color: "yellow", tags: "old" },
  });
  const items = await outbox.list();
  assert.equal(items.length, 1);
  assert.equal(items[0].clientTs, "2026-04-01T12:05:00.000Z");
  assert.equal(items[0].payload.note, "newer note");
  assert.equal(items[0].payload.color, "green");
  assert.equal(items[0].payload.tags, "fresh");
}

// 13. clearProgress preserves unrelated queued sessionMinutes when sentSessionMinutes is 0
{
  const outbox = createOfflineOutbox({ indexedDBImpl: null });
  await outbox.enqueue({
    op: "progress",
    bookId: 12,
    cfi: "c-old",
    pct: 20,
    clientTs: "2026-04-01T12:00:00.000Z",
    sessionMinutes: 5,
  });
  await outbox.clearProgress(12, { sentSessionMinutes: 0, sentClientTs: "2026-04-01T12:05:00.000Z" });
  const left = await outbox.list();
  assert.equal(left.length, 1, "older queued progress with unsynced minutes must remain");
  assert.equal(left[0].sessionMinutes, 5);
}

// 14. Exported offline helpers tempAnnotationId and isTransientError
{
  assert.ok(tempAnnotationId("cid-abc") < 0);
  assert.equal(tempAnnotationId("cid-abc"), tempAnnotationId("cid-abc"));
  assert.equal(isTransientError(new TypeError("offline")), true);
  assert.equal(isTransientError({ status: 408 }), true);
  assert.equal(isTransientError({ status: 429 }), true);
  assert.equal(isTransientError({ status: 503 }), true);
  assert.equal(isTransientError({ status: 400 }), false);
  assert.equal(isTransientError({ status: 401 }), false);
  assert.equal(isTransientError({ status: 401 }, { includeAuth: true }), true);
  assert.equal(isTransientError({ status: 404 }), false);
}

console.log("test_offline_book_cache OK");
