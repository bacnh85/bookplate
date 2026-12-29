import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const swSource = fs.readFileSync(path.join(ROOT, "web/sw.js"), "utf8");

function loadServiceWorker({ fetchImpl } = {}) {
  const listeners = new Map();
  const cacheStore = new Map();

  function matchMap(map, req, opts) {
    const raw = typeof req === "string" ? req : req.url;
    if (map.has(raw)) return map.get(raw);
    if (opts?.ignoreSearch) {
      const targetPath = new URL(raw, "https://books.example.test").pathname;
      for (const [k, v] of map.entries()) {
        if (new URL(k, "https://books.example.test").pathname === targetPath) return v;
      }
    }
    return undefined;
  }

  function makeCache(name) {
    if (!cacheStore.has(name)) cacheStore.set(name, new Map());
    const map = cacheStore.get(name);
    return {
      async addAll() {},
      async match(req, opts) {
        return matchMap(map, req, opts);
      },
      async put(req, res) {
        const key = typeof req === "string" ? req : req.url;
        map.set(key, res);
      },
    };
  }

  const context = {
    URL,
    Response,
    Headers,
    location: { origin: "https://books.example.test" },
    self: {
      addEventListener(type, fn) {
        listeners.set(type, fn);
      },
      skipWaiting() {},
      clients: { claim() {} },
    },
    caches: {
      async open(name) {
        return makeCache(name);
      },
      async match(req, opts) {
        for (const map of cacheStore.values()) {
          const hit = matchMap(map, req, opts);
          if (hit !== undefined) return hit;
        }
        return undefined;
      },
      async keys() {
        return Array.from(cacheStore.keys());
      },
      async delete(name) {
        return cacheStore.delete(name);
      },
    },
    async fetch(req) {
      if (fetchImpl) return fetchImpl(req);
      return new Response("{}", {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    },
  };

  vm.runInNewContext(swSource, context, { filename: "web/sw.js" });
  return { context, listeners, cacheStore };
}

const { context, listeners } = loadServiceWorker();
const fetchHandler = listeners.get("fetch");
assert.equal(typeof fetchHandler, "function", "web/sw.js must register a fetch listener");
assert.equal(
  typeof context.isOfflineCacheableApi,
  "function",
  "web/sw.js must expose top-level isOfflineCacheableApi(urlOrPath)",
);

// 1. Allowlisted offline-safe GET API paths (with and without query strings)
const allowlistedPaths = [
  "/api/books",
  "/api/books?limit=50&offset=0",
  "/api/books?group_editions=1",
  "/api/books/1",
  "/api/books/42",
  "/api/books/42?include=meta",
  "/api/books/42/cover",
  "/api/books/42/cover?v=123",
  "/api/books/42/file",
  "/api/books/42/file?reader=1",
  "/api/books/42/annotations",
  "/api/books/42/annotations?include_shared=1",
  "/api/collections",
  "/api/collections?editable_only=1",
  "/api/fonts",
  "/api/fonts/MyFont.woff2",
  "/api/fonts/MyFont.ttf?v=1",
  "/api/fonts/MyFont.otf",
  "https://books.example.test/api/books/7/file?reader=1",
];
for (const p of allowlistedPaths) {
  assert.equal(
    context.isOfflineCacheableApi(p),
    true,
    `Expected allowlisted path to be cacheable: ${p}`,
  );
}

// 2. Non-allowlisted, sensitive, mutating-subresource, traversal, and future unknown API paths
const rejectedPaths = [
  "/api/auth/login",
  "/api/auth/oidc/login",
  "/api/admin/users",
  "/api/admin/backup",
  "/api/me",
  "/api/sources/search",
  "/api/zlib/search",
  "/api/ai/chat",
  "/api/ai/chat/stream",
  "/api/notebook/highlights",
  "/api/vocab",
  "/api/review/today",
  "/api/tokens",
  "/api/annotations/export.md",
  "/api/annotations/export.json",
  "/api/books/1/shares",
  "/api/books/1/progress",
  "/api/books/1/reads",
  "/api/books/1/group",
  "/api/books/abc",
  "/api/books/1/file/extra",
  "/api/collections/1/shares",
  "/api/public-links",
  "/api/kobo/config",
  "/api/kobo/token",
  "/api/integrations/hardcover",
  "/api/trash",
  "/api/health",
  "/api/koreader/healthcheck",
  "/api/translate",
  "/api/tts",
  "/api/tts/config",
  "/api/fonts/../admin/users",
  "/api/fonts/..%2fadmin%2fusers",
  "/api/fonts/sub/MyFont.ttf?v=1",
  "/api/fonts/MyFont.txt",
  "/api/fonts/.hidden.woff2",
  "/api/fonts/",
  "/api/future-secret/data",
  "/api/unknown-router/items",
  "/api/books/1/../admin/users",
  "/not-api/books",
];
for (const p of rejectedPaths) {
  assert.equal(
    context.isOfflineCacheableApi(p),
    false,
    `Expected non-allowlisted path to fail closed: ${p}`,
  );
}

// 3. Synthetic fetch event dispatch
async function dispatchFetch(urlPath, method = "GET") {
  let respondedWith = null;
  let waitedOn = null;
  const fullUrl = urlPath.startsWith("http")
    ? urlPath
    : `https://books.example.test${urlPath}`;
  fetchHandler({
    request: {
      url: fullUrl,
      method,
      headers: new Headers(),
    },
    respondWith(promise) {
      respondedWith = promise;
    },
    waitUntil(promise) {
      waitedOn = promise;
    },
  });
  const response = respondedWith ? await respondedWith : null;
  if (waitedOn) await waitedOn;
  return { handled: respondedWith !== null, response };
}

// Non-GET methods to allowlisted routes must bypass SW
for (const method of ["POST", "PUT", "DELETE", "PATCH"]) {
  const res = await dispatchFetch("/api/books", method);
  assert.equal(res.handled, false, `${method} /api/books must bypass SW`);
}

// Non-static server routes must bypass SW
for (const bypassPath of [
  "/kobo/abc/v1/library/sync",
  "/s/share-token",
  "/mcp",
  "/opds",
  "/opds/v1/catalog",
  "/docs",
  "/docs/oauth2-redirect",
  "/redoc",
  "/openapi.json",
]) {
  const res = await dispatchFetch(bypassPath, "GET");
  assert.equal(res.handled, false, `GET ${bypassPath} must bypass SW`);
}

// Cross-origin requests must bypass SW
{
  const res = await dispatchFetch("https://other.example.test/api/books", "GET");
  assert.equal(res.handled, false, "Cross-origin request must bypass SW");
}

// Non-allowlisted /api/ paths must bypass SW (fail closed)
for (const blockedApi of [
  "/api/auth/login",
  "/api/admin/users",
  "/api/future-secret/data",
  "/api/books/1/progress",
  "/api/books/1/shares",
  "/api/fonts/../admin/users",
  "/api/kobo/config",
  "/api/public-links",
  "/api/integrations/hardcover",
  "/api/notebook/highlights",
  "/api/vocab",
  "/api/review/today",
  "/api/translate",
  "/api/tts",
  "/api/annotations/export.md",
]) {
  const res = await dispatchFetch(blockedApi, "GET");
  assert.equal(res.handled, false, `GET ${blockedApi} must bypass SW`);
}

// Allowlisted GET /api/ paths must be handled by SW
for (const allowedApi of [
  "/api/books?limit=50&offset=0",
  "/api/books/42",
  "/api/books/42/cover?v=99",
  "/api/books/42/file?reader=1",
  "/api/books/42/annotations?include_shared=1",
  "/api/collections?editable_only=1",
  "/api/fonts",
  "/api/fonts/custom.woff2",
]) {
  const res = await dispatchFetch(allowedApi, "GET");
  assert.equal(res.handled, true, `GET ${allowedApi} must be handled by SW`);
  assert.equal(res.response?.status, 200, `GET ${allowedApi} should return 200`);
}

// 4. Offline annotations fallback matches across ?include_shared=1 and base URL,
//    while non-annotation API queries (like /api/books?q=foo) do NOT cross-match.
{
  let netDown = false;
  const sw = loadServiceWorker({
    fetchImpl: async () => {
      if (netDown) throw new TypeError("Failed to fetch");
      return new Response("[]", {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    },
  });
  const fh = sw.listeners.get("fetch");
  const send = async (urlPath) => {
    let rw = null;
    let wu = null;
    fh({
      request: { url: `https://books.example.test${urlPath}`, method: "GET", headers: new Headers() },
      respondWith(p) { rw = p; },
      waitUntil(p) { wu = p; },
    });
    const r = rw ? await rw : null;
    if (wu) await wu;
    return r;
  };
  const apiCache = await sw.context.caches.open("bookplate-api-v1");
  await apiCache.put("https://books.example.test/api/books/99/annotations", new Response('[{"id":1}]', { status: 200 }));
  await apiCache.put("https://books.example.test/api/books?q=dune", new Response('[{"id":7}]', { status: 200 }));
  netDown = true;

  const sharedFallback = await send("/api/books/99/annotations?include_shared=1");
  assert.equal(sharedFallback.status, 200);
  assert.equal(await sharedFallback.text(), '[{"id":1}]');

  const noCrossMatch = await send("/api/books?q=other");
  assert.equal(noCrossMatch.status, 503);

  // Unstamped /foliate-js/vendor/pdfjs/* requests hit stamped entries in VERSION cache
  let pdfWorkerFetched = false;
  const swPdf = loadServiceWorker({
    fetchImpl: async () => {
      pdfWorkerFetched = true;
      return new Response("net", { status: 200 });
    },
  });
  const verCache = await swPdf.context.caches.open("bookplate-dev");
  await verCache.put(
    "https://books.example.test/foliate-js/vendor/pdfjs/pdf.worker.mjs?v=abc123def456",
    new Response("cached-worker", { status: 200 }),
  );
  let rw = null;
  let wu = null;
  swPdf.listeners.get("fetch")({
    request: {
      url: "https://books.example.test/foliate-js/vendor/pdfjs/pdf.worker.mjs",
      method: "GET",
      headers: new Headers(),
    },
    respondWith(p) { rw = p; },
    waitUntil(p) { wu = p; },
  });
  const workerRes = await rw;
  if (wu) await wu;
  assert.equal(workerRes.status, 200);
  assert.equal(await workerRes.text(), "cached-worker");
  assert.equal(pdfWorkerFetched, true, "stale-while-revalidate still refreshes in background");
}

console.log("test_sw_allowlist.mjs: ok");
