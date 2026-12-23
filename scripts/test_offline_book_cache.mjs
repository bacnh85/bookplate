import assert from "node:assert/strict";
import {
  API_CACHE_NAME,
  offlineFileUrl,
  clearOfflineApiCache,
  createOfflineBookCache,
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

// 3. saveBook caches file, metadata, AND annotations for PDF and EPUB books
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
    "/api/books/11/file",
  ]);

  await cache.saveBook({ id: 22, ext: "pdf", title: "Paper" });
  assert.deepEqual(mem.storeKeys(), [
    "/api/books/11",
    "/api/books/11/annotations",
    "/api/books/11/file",
    "/api/books/22",
    "/api/books/22/annotations",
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
      if (url.endsWith("/annotations")) throw new TypeError("offline");
      return new Response("ok", { status: 200 });
    },
  });
  await cacheAnnoDown.saveBook({ id: 35, ext: "pdf" });
  assert.deepEqual(mem.storeKeys(), [
    "/api/books/35",
    "/api/books/35/file?reader=1",
  ]);
}

// 5. clearBook removes file, ?reader=1, metadata, and annotations only for that book
{
  const mem = makeMemoryCaches();
  const cache = createOfflineBookCache({
    cachesImpl: mem.cachesImpl,
    fetchImpl: async () => new Response("ok", { status: 200 }),
  });
  await cache.saveBook({ id: 1, ext: "epub" });
  await cache.saveBook({ id: 2, ext: "pdf" });

  await cache.clearBook(2);
  assert.deepEqual(mem.storeKeys(), [
    "/api/books/1",
    "/api/books/1/annotations",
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

console.log("test_offline_book_cache OK");
