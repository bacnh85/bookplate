/* Bookplate service worker — offline shell + offline reading.
   Static shell: cache-first with background revalidate.
   Offline-safe API reads (explicit allowlist only):
   - Shelf list, book detail, cover, annotations, collections, custom fonts:
     network-first, cache fallback (offline shows cached shelf/reader data).
   - Book files: cached whole on first full-body fetch; Range requests are
     answered by slicing the cached body (206 + Content-Range synthesized).
   Fail closed: anything but GET and any non-allowlisted /api/ or server route
   bypasses the service worker completely. */
const VERSION = "bookplate-dev";
/* app/assets.py:_render_sw() dynamically appends all web/js/*.js modules and fingerprints SHELL entries at serve time. */
const SHELL = [
  "/", "/index.html", "/reader.html", "/app.css", "/app.js", "/reader.js",
  "/manifest.webmanifest", "/fonts/Literata-VF.woff2",
  "/fonts/Literata-Italic-VF.woff2", "/icons/icon-192.png", "/icons/icon-512.png",
];
const API_CACHE = "bookplate-api-v1";

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(VERSION).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== VERSION && k !== API_CACHE)
        .map((k) => caches.delete(k))))
      .then(() => self.clients.claim()));
});

const BOOK_FILE_RE = /^\/api\/books\/\d+\/file$/;
const BOOK_ANNOTATIONS_RE = /^\/api\/books\/\d+\/annotations$/;
const isBookFile = (url) => BOOK_FILE_RE.test(url.pathname);

const OFFLINE_CACHEABLE_API_PATTERNS = [
  /^\/api\/books$/,
  /^\/api\/books\/\d+$/,
  /^\/api\/books\/\d+\/cover$/,
  BOOK_FILE_RE,
  /^\/api\/books\/\d+\/annotations$/,
  /^\/api\/collections$/,
];

function isAllowedFontPath(pathname) {
  if (pathname === "/api/fonts") return true;
  if (!pathname.startsWith("/api/fonts/")) return false;
  const rawName = pathname.slice("/api/fonts/".length);
  if (!rawName || rawName.includes("/")) return false;
  let name;
  try {
    name = decodeURIComponent(rawName);
  } catch {
    return false;
  }
  if (!name || name.includes("/") || name.includes("\\") || name.includes("..") || name.startsWith(".")) {
    return false;
  }
  return /\.(?:woff2|ttf|otf)$/i.test(name);
}

function isOfflineCacheableApi(urlOrPath) {
  let pathname;
  try {
    pathname = new URL(urlOrPath, "http://local").pathname;
  } catch {
    return false;
  }
  return (
    isAllowedFontPath(pathname) ||
    OFFLINE_CACHEABLE_API_PATTERNS.some((re) => re.test(pathname))
  );
}

async function respondWithRange(request, url) {
  const cache = await caches.open(API_CACHE);
  const cached = await cache.match(url.pathname + url.search);
  if (!cached) return null;
  const range = request.headers.get("range");
  if (!range) return cached;
  const buf = await cached.arrayBuffer();
  const m = /bytes=(\d*)-(\d*)/.exec(range);
  let start = m && m[1] ? parseInt(m[1], 10) : 0;
  let end = m && m[2] ? parseInt(m[2], 10) : buf.byteLength - 1;
  if (isNaN(start) || start >= buf.byteLength) {
    return new Response(null, { status: 416,
      headers: { "Content-Range": `bytes */${buf.byteLength}` } });
  }
  end = Math.min(end, buf.byteLength - 1);
  return new Response(buf.slice(start, end + 1), {
    status: 206,
    headers: {
      "Content-Type": cached.headers.get("Content-Type") || "application/octet-stream",
      "Content-Range": `bytes ${start}-${end}/${buf.byteLength}`,
      "Content-Length": String(end - start + 1),
      "Accept-Ranges": "bytes",
    },
  });
}

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (url.origin !== location.origin) return;
  const path = url.pathname;

  if (e.request.method !== "GET") return;
  // bypass non-static server endpoints
  if (
    path.startsWith("/kobo/") ||
    path.startsWith("/s/") ||
    path === "/mcp" ||
    path === "/opds" ||
    path.startsWith("/opds/") ||
    path === "/docs" ||
    path.startsWith("/docs/") ||
    path === "/redoc" ||
    path === "/openapi.json"
  ) return;

  // fail closed: only explicitly allowlisted offline-safe GET /api/ endpoints are cached
  if (path.startsWith("/api/") && !isOfflineCacheableApi(url)) return;

  // book files: serve Range requests from the cache; cache whole bodies
  if (isBookFile(url)) {
    e.respondWith((async () => {
      const fromCache = await respondWithRange(e.request, url);
      if (fromCache) return fromCache;
      const network = await fetch(e.request);
      // only cache complete 200 bodies — partials would corrupt future slices
      if (network.status === 200 && !e.request.headers.get("range")) {
        const cache = await caches.open(API_CACHE);
        await cache.put(url.pathname + url.search, network.clone());
      }
      return network;
    })());
    return;
  }

  // library JSON + covers: network-first with cache fallback
  if (path.startsWith("/api/")) {
    e.respondWith((async () => {
      try {
        const r = await fetch(e.request);
        if (r.ok) {
          const cache = await caches.open(API_CACHE);
          cache.put(e.request, r.clone());
        }
        return r;
      } catch {
        const cached = await caches.match(e.request)
          || (BOOK_ANNOTATIONS_RE.test(path) ? await caches.match(e.request, { ignoreSearch: true }) : null);
        if (cached) return cached;
        return new Response(JSON.stringify({ offline: true }), {
          status: 503, headers: { "Content-Type": "application/json" } });
      }
    })());
    return;
  }

  // static shell + foliate modules + fonts: cache-first, background revalidate
  // Unstamped /foliate-js/vendor/pdfjs/* URLs (pdf.worker.mjs + CSS built via
  // new URL(..., import.meta.url)) match the current VERSION's stamped precache.
  const isUnstampedPdfjs = !url.search && path.startsWith("/foliate-js/vendor/pdfjs/");
  e.respondWith((async () => {
    const cached = await caches.match(e.request)
      || (isUnstampedPdfjs ? await caches.match(e.request, { ignoreSearch: true }) : null);
    if (cached) {
      // background revalidate (stale-while-revalidate)
      e.waitUntil(fetch(e.request).then((r) => {
        if (r.status === 200) caches.open(VERSION).then((c) => c.put(e.request, r.clone()));
      }).catch(() => {}));
      return cached;
    }
    // exact miss: try network first for new stamped assets, falling back to any
    // stamped version only when offline so a new deploy never serves stale JS/CSS.
    try {
      const r = await fetch(e.request);
      if (r.status === 200) caches.open(VERSION).then((c) => c.put(e.request, r.clone()));
      return r;
    } catch {
      const anyVersion = await caches.match(e.request, { ignoreSearch: true });
      return anyVersion || new Response("offline", { status: 503 });
    }
  })());
});

self.addEventListener("message", (e) => {
  if (e.data && e.data.type === "CLEAR_API_CACHE") {
    e.waitUntil(caches.delete(API_CACHE));
  }
});
