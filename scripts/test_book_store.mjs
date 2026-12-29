import assert from "node:assert/strict";
import {
  STORE_EXTS,
  STORE_MAX_EMPTY_SKIPS,
  STORE_SEARCH_DEBOUNCE_MS,
  STORE_SOURCES,
  validateStoreExt,
  rowSource,
  normDedupText,
  storeDedupKeys,
  filterNewStoreRows,
  normalizeTotalPages,
  formatStoreStatus,
  formatPartialErrors,
  createBookStore,
} from "../web/js/book_store.js";

function createFakeStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    data,
    get: (k) => (data.has(k) ? data.get(k) : null),
    set: (k, v) => { data.set(k, String(v)); },
    remove: (k) => { data.delete(k); },
  };
}

function createFakeScheduler() {
  let nextId = 1;
  const timers = new Map();
  return {
    setTimeout(fn, ms) {
      const id = nextId++;
      timers.set(id, { fn, ms });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    get activeCount() {
      return timers.size;
    },
    get delays() {
      return [...timers.values()].map((t) => t.ms);
    },
    async flushAll() {
      const list = [...timers.entries()];
      timers.clear();
      for (const [, t] of list) await t.fn();
    },
  };
}

function createFakeTransport(handler = async () => ({ results: [], total_pages: 1, has_more: false })) {
  const calls = [];
  return {
    calls,
    async request(path, opts = {}) {
      const entry = { path, opts };
      calls.push(entry);
      return handler(entry);
    },
  };
}

function createFakeDownloadQueue() {
  const enqueued = [];
  return {
    enqueued,
    async enqueue(item) {
      enqueued.push(item);
      return { id: 1, zlib_id: String(item.id), status: "queued" };
    },
  };
}

// Slice 1: absorbed pure helpers, dedup edge cases, status formatting, partial-error prototype safety
{
  assert.deepEqual(STORE_EXTS, ["epub", "pdf", "mobi", "azw", "azw3", "prc", "fb2", "cbz"]);
  assert.equal(STORE_MAX_EMPTY_SKIPS, 3);
  assert.equal(validateStoreExt("epub"), "epub");
  assert.equal(validateStoreExt("PDF"), "pdf");
  assert.equal(validateStoreExt("  Mobi "), "mobi");
  assert.equal(validateStoreExt("txt"), "");
  assert.equal(validateStoreExt(null), "");

  assert.equal(rowSource({ source: "libgen" }), "libgen");
  assert.equal(rowSource({ source: "zlibrary" }), "zlib");
  assert.equal(rowSource({ source: "zlib" }), "zlib");
  assert.equal(rowSource({ source: "unknown" }), "zlib");
  assert.equal(rowSource(null), "zlib");

  assert.equal(normDedupText("Dune: Messiah!"), "dune messiah");
  assert.deepEqual(storeDedupKeys(null), []);

  const seen = new Set();
  const deduped = filterNewStoreRows([
    null,
    undefined,
    "bad",
    { id: 0, source: "zlibrary", name: "Zero Book", authors: "Alice", extension: "epub" },
    { id: "0", source: "zlibrary", name: "Zero Book", authors: "Alice", extension: "epub" },
    { id: "ABC123", source: "zlibrary", name: "Dune", authors: "Frank Herbert, Brian", extension: "EPUB" },
    { id: "abc123", source: "zlibrary", name: "Dune", authors: "Frank Herbert", extension: "epub" },
    { id: "d41d8cd98f00b204e9800998ecf8427e", source: "libgen", name: "Dune!", authors: "Frank Herbert", extension: "epub" },
    { id: "999", source: "zlibrary", name: "Other", md5: "D41D8CD98F00B204E9800998ECF8427E", extension: "pdf" },
    { id: "777", source: "libgen", name: "Unique Title", authors: "Bob", extension: "pdf" },
  ], seen);
  assert.equal(deduped.length, 3, `expected 3 unique rows, got ${deduped.length}`);
  assert.deepEqual(deduped.map((r) => r.name), ["Zero Book", "Dune", "Unique Title"]);

  assert.equal(normalizeTotalPages(5), 5);
  assert.equal(normalizeTotalPages(null), null);
  assert.equal(normalizeTotalPages(undefined), null);
  assert.equal(normalizeTotalPages(0), null);
  assert.equal(normalizeTotalPages(-2), null);
  assert.equal(normalizeTotalPages("5"), null);
  assert.equal(normalizeTotalPages(1.5), null);

  assert.equal(formatStoreStatus({ query: "", loading: false, page: 0, totalPages: null, resultCount: 0, hasMore: false }), "");
  assert.equal(formatStoreStatus({ query: "dune", loading: true, loadingPage: 1, page: 0, totalPages: null, resultCount: 0, hasMore: false }), "Searching…");
  assert.equal(formatStoreStatus({ query: "dune", loading: true, loadingPage: 2, page: 1, totalPages: 5, resultCount: 20, hasMore: true }), "20 results · Loading page 2…");
  assert.equal(formatStoreStatus({ query: "dune", loading: false, page: 6, totalPages: 5, resultCount: 120, hasMore: true }), "120 results · Page 6");
  assert.equal(formatStoreStatus({ query: "dune", loading: false, page: 2, totalPages: 5, resultCount: 40, hasMore: true }), "40 results · Page 2 of 5");
  assert.equal(formatStoreStatus({ query: "dune", loading: false, page: 1, totalPages: 1, resultCount: 0, hasMore: false }), "");
  assert.equal(formatStoreStatus({ query: "dune", loading: false, page: 1, totalPages: 1, resultCount: 1, hasMore: false }), "1 result · Page 1 of 1");

  const srcs = { libgen: { label: "LibGen" } };
  assert.equal(formatPartialErrors(null, 1, srcs), "");
  assert.equal(formatPartialErrors({}, 1, srcs), "");
  assert.equal(
    formatPartialErrors({ zlibrary: "timeout", libgen: "503", toString: "weird" }, 3, srcs),
    "Partial results on page 3 — Z-Library: timeout · LibGen: 503 · toString: weird",
  );
}

// Slice 2: filter persistence via injected storage and resetSession()
{
  const storage = createFakeStorage({
    findSource: "libgen",
    storeExt: "EPUB",
    storeLang: "English",
  });
  const transport = createFakeTransport();
  const store = createBookStore({
    transport,
    downloadQueue: createFakeDownloadQueue(),
    storage,
    scheduler: createFakeScheduler(),
  });

  assert.equal(store.getSnapshot().source, "libgen");
  assert.equal(store.getSnapshot().ext, "epub");
  assert.equal(store.getSnapshot().lang, "English");

  // Invalid stored values fall back cleanly
  const badStore = createBookStore({
    transport,
    storage: createFakeStorage({ findSource: "bogus", storeExt: "exe", storeLang: "" }),
    scheduler: createFakeScheduler(),
  });
  assert.equal(badStore.getSnapshot().source, "all");
  assert.equal(badStore.getSnapshot().ext, "");
  assert.equal(badStore.getSnapshot().lang, "");

  // Updates persist to storage
  store.setSource("zlib", { search: false });
  assert.equal(store.getSnapshot().source, "zlib");
  assert.equal(storage.get("findSource"), "zlib");

  // persist: false updates runtime state without overwriting stored preference
  store.setSource("all", { search: false, persist: false });
  assert.equal(store.getSnapshot().source, "all");
  assert.equal(storage.get("findSource"), "zlib");

  store.setExt("PDF", { search: false });
  assert.equal(store.getSnapshot().ext, "pdf");
  assert.equal(storage.get("storeExt"), "pdf");

  store.setLang("French", { search: false });
  assert.equal(store.getSnapshot().lang, "French");
  assert.equal(storage.get("storeLang"), "French");

  // setExt / setLang with query triggers page-1 search with ext & lang params
  store.setExt("epub", { search: true, query: "dune" });
  store.setLang("English", { search: true, query: "dune" });
  assert.ok(transport.calls.some((c) => c.path.includes("ext=epub")));
  assert.ok(transport.calls.some((c) => c.path.includes("ext=epub&lang=English")));

  // resetSession clears persisted keys and resets filters to defaults
  store.resetSession();
  assert.equal(store.getSnapshot().source, "all");
  assert.equal(store.getSnapshot().ext, "");
  assert.equal(store.getSnapshot().lang, "");
  assert.equal(storage.get("findSource"), null);
  assert.equal(storage.get("storeExt"), null);
  assert.equal(storage.get("storeLang"), null);
}

// Slice 3: debounced search & cancellation via injected scheduler
{
  const scheduler = createFakeScheduler();
  const transport = createFakeTransport(async () => ({
    results: [{ id: "1", source: "zlibrary", name: "Dune", authors: "Frank Herbert", extension: "epub" }],
    total_pages: 1,
    has_more: false,
  }));
  const store = createBookStore({
    transport,
    downloadQueue: createFakeDownloadQueue(),
    storage: createFakeStorage(),
    scheduler,
  });

  // Rapid typing collapses into a single delayed request
  store.searchDebounced("d");
  store.searchDebounced("du");
  store.searchDebounced("dune");
  assert.equal(scheduler.activeCount, 1);
  assert.deepEqual(scheduler.delays, [STORE_SEARCH_DEBOUNCE_MS]);
  assert.equal(transport.calls.length, 0);

  await scheduler.flushAll();
  assert.equal(transport.calls.length, 1);
  assert.ok(transport.calls[0].path.includes("q=dune&page=1"));
  assert.equal(store.getSnapshot().resultCount, 1);

  // reset() cancels pending debounce timer
  store.searchDebounced("pending");
  assert.equal(scheduler.activeCount, 1);
  store.reset({ clearQuery: true });
  assert.equal(scheduler.activeCount, 0);
  await scheduler.flushAll();
  assert.equal(transport.calls.length, 1);

  // Immediate search(q, 1) cancels pending debounce timer
  store.searchDebounced("stale-debounce");
  assert.equal(scheduler.activeCount, 1);
  await store.search("fresh", 1);
  assert.equal(scheduler.activeCount, 0);
  assert.equal(transport.calls.length, 2);
  assert.ok(transport.calls[1].path.includes("q=fresh&page=1"));

  // cancelDebounce() cancels pending timer without clearing existing results
  store.searchDebounced("ignored");
  store.cancelDebounce();
  assert.equal(scheduler.activeCount, 0);
  assert.equal(store.getSnapshot().resultCount, 1);

  // Empty query resets feed without making a request
  await store.search("   ", 1);
  assert.equal(transport.calls.length, 2);
  assert.equal(store.getSnapshot().query, "");
  assert.equal(store.getSnapshot().resultCount, 0);
}

// Slice 4: pagination, cross-source dedup across pages, superseded search cancellation
{
  const deferred = new Map();
  const transport = createFakeTransport(({ path }) => {
    const u = new URL(path, "http://local");
    const key = `${u.searchParams.get("q")}:${u.searchParams.get("page")}`;
    return new Promise((resolve, reject) => {
      deferred.set(key, { resolve, reject, path });
    });
  });
  const store = createBookStore({
    transport,
    downloadQueue: createFakeDownloadQueue(),
    storage: createFakeStorage(),
    scheduler: createFakeScheduler(),
  });

  // Start page 1 search, supersede with a newer search before first resolves
  const pOld = store.search("old-query", 1);
  const pNew = store.search("dune", 1);
  const vAfterNew = store.getSnapshot().feedVersion;

  // Rejecting superseded search must be ignored
  deferred.get("old-query:1").reject(new Error("network down"));
  await pOld;
  assert.equal(store.getSnapshot().loading, true);
  assert.equal(store.getSnapshot().error, null);
  assert.equal(store.getSnapshot().query, "dune");

  // Resolve current search page 1
  deferred.get("dune:1").resolve({
    results: [
      { id: "10", source: "zlibrary", name: "Dune", authors: "Frank Herbert", extension: "epub" },
      { id: "11", source: "libgen", name: "Dune Messiah", authors: "Frank Herbert", extension: "epub" },
    ],
    total_pages: 3,
    has_more: true,
  });
  await pNew;
  assert.equal(store.getSnapshot().page, 1);
  assert.equal(store.getSnapshot().totalPages, 3);
  assert.equal(store.getSnapshot().hasMore, true);
  assert.equal(store.getSnapshot().resultCount, 2);
  assert.equal(store.getSnapshot().statusText, "2 results · Page 1 of 3");

  // loadNextPage appends deduplicated rows without resetting feedVersion
  const p2 = store.loadNextPage();
  assert.equal(store.getSnapshot().loading, true);
  assert.equal(store.getSnapshot().loadingPage, 2);
  assert.equal(store.getSnapshot().statusText, "2 results · Loading page 2…");

  // Duplicate loadNextPage while loading is ignored
  await store.loadNextPage();
  assert.equal(transport.calls.length, 3);

  deferred.get("dune:2").resolve({
    results: [
      { id: "99", source: "libgen", name: "Dune!", authors: "Frank Herbert", extension: "epub" }, // dup by meta
      { id: "12", source: "zlibrary", name: "Children of Dune", authors: "Frank Herbert", extension: "epub" },
    ],
    total_pages: 3,
    has_more: false,
  });
  await p2;
  assert.equal(store.getSnapshot().feedVersion, vAfterNew);
  assert.equal(store.getSnapshot().page, 2);
  assert.equal(store.getSnapshot().hasMore, false);
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.name), ["Dune", "Dune Messiah", "Children of Dune"]);

  // Superseded resolved response also ignored
  const p3 = store.search("first", 1);
  const p4 = store.search("second", 1);
  deferred.get("first:1").resolve({
    results: [{ id: "bad", source: "zlibrary", name: "WRONG" }],
    total_pages: 1,
    has_more: false,
  });
  await p3;
  assert.equal(store.getSnapshot().query, "second");
  assert.equal(store.getSnapshot().resultCount, 0);
  deferred.get("second:1").resolve({
    results: [{ id: "ok", source: "zlibrary", name: "RIGHT" }],
    total_pages: 1,
    has_more: false,
  });
  await p4;
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.name), ["RIGHT"]);
}

// Slice 5: 3-page empty-skip pause, manual resume, and inactive-view guard
{
  const pages = {
    1: { results: [], total_pages: 6, has_more: true },
    2: { results: [], total_pages: 6, has_more: true },
    3: { results: [], total_pages: 6, has_more: true },
    4: { results: [{ id: "40", source: "zlibrary", name: "Found On Page 4", authors: "A", extension: "epub" }], total_pages: 6, has_more: true },
  };
  let active = true;
  const transport = createFakeTransport(async ({ path }) => {
    const u = new URL(path, "http://local");
    const p = Number(u.searchParams.get("page"));
    return pages[p] || { results: [], total_pages: 6, has_more: false };
  });
  const store = createBookStore({
    transport,
    downloadQueue: createFakeDownloadQueue(),
    storage: createFakeStorage(),
    scheduler: createFakeScheduler(),
    isActive: () => active,
  });

  await store.search("rare", 1);
  assert.equal(transport.calls.length, 3, "should auto-advance through exactly 3 empty pages");
  assert.equal(store.getSnapshot().page, 3);
  assert.equal(store.getSnapshot().emptyStreak, 3);
  assert.equal(store.getSnapshot().pausedEmpty, true);
  assert.equal(store.getSnapshot().hasMore, true);

  // loadNextPage respects pausedEmpty
  await store.loadNextPage();
  assert.equal(transport.calls.length, 3);

  // Manual resume continues on page 4 and clears pause/streak when rows arrive
  await store.continueAfterEmptyPause();
  assert.equal(transport.calls.length, 4);
  assert.equal(store.getSnapshot().page, 4);
  assert.equal(store.getSnapshot().pausedEmpty, false);
  assert.equal(store.getSnapshot().emptyStreak, 0);
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.name), ["Found On Page 4"]);

  // Inactive view stops auto-skipping after a single empty page
  active = false;
  const store2 = createBookStore({
    transport: createFakeTransport(async () => ({ results: [], total_pages: 5, has_more: true })),
    downloadQueue: createFakeDownloadQueue(),
    storage: createFakeStorage(),
    scheduler: createFakeScheduler(),
    isActive: () => active,
  });
  await store2.search("hidden", 1);
  assert.equal(store2.getSnapshot().page, 1);
  assert.equal(store2.getSnapshot().pausedEmpty, false);
  assert.equal(store2.getSnapshot().emptyStreak, 1);
}

// Slice 6: partial-source warnings, same-page retry, error retry, restoreFocus transitions
{
  let attempt = 0;
  const transport = createFakeTransport(async ({ path }) => {
    const u = new URL(path, "http://local");
    const q = u.searchParams.get("q");
    const p = Number(u.searchParams.get("page"));
    attempt += 1;
    if (q === "partial" && p === 1 && attempt === 1) {
      return {
        results: [{ id: "1", source: "zlibrary", name: "Healthy Book", authors: "Alice", extension: "epub" }],
        total_pages: 1,
        has_more: false,
        errors: { libgen: "503" },
      };
    }
    if (q === "partial" && p === 1 && attempt === 2) {
      return {
        results: [
          { id: "1", source: "zlibrary", name: "Healthy Book", authors: "Alice", extension: "epub" },
          { id: "2", source: "libgen", name: "Recovered Book", authors: "Bob", extension: "pdf" },
        ],
        total_pages: 1,
        has_more: false,
        errors: {},
      };
    }
    if (q === "fail-p1" && p === 1 && attempt === 3) {
      throw new Error("boom");
    }
    if (q === "fail-p1" && p === 1 && attempt === 4) {
      return {
        results: [{ id: "3", source: "zlibrary", name: "After Retry", authors: "C", extension: "epub" }],
        total_pages: 2,
        has_more: true,
      };
    }
    if (q === "fail-p1" && p === 2 && attempt === 5) {
      throw new Error("page2 timeout");
    }
    if (q === "fail-p1" && p === 2 && attempt === 6) {
      return {
        results: [{ id: "4", source: "zlibrary", name: "Page 2 OK", authors: "D", extension: "epub" }],
        total_pages: 2,
        has_more: false,
      };
    }
    return { results: [], total_pages: 1, has_more: false };
  });

  const store = createBookStore({
    transport,
    downloadQueue: createFakeDownloadQueue(),
    storage: createFakeStorage(),
    scheduler: createFakeScheduler(),
  });

  await store.search("partial", 1);
  assert.equal(store.getSnapshot().partialEnd, true);
  assert.equal(store.getSnapshot().partialWarning, "Partial results on page 1 — LibGen: 503");
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.name), ["Healthy Book"]);

  // Same-page retry preserves healthy rows, deduplicates, and appends recovered rows
  await store.retryPage();
  assert.equal(store.getSnapshot().partialEnd, false);
  assert.equal(store.getSnapshot().partialWarning, "");
  assert.equal(store.getSnapshot().restoreFocus, "row");
  store.clearRestoreFocus();
  assert.equal(store.getSnapshot().restoreFocus, null);
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.name), ["Healthy Book", "Recovered Book"]);

  // Page 1 error & retryError()
  await store.search("fail-p1", 1);
  assert.equal(store.getSnapshot().error, "boom");
  assert.equal(store.getSnapshot().hasMore, false);
  await store.retryError();
  assert.equal(store.getSnapshot().error, null);
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.name), ["After Retry"]);

  // Page 2 error preserves page 1 rows & retryError() retries page 2
  await store.loadNextPage();
  assert.equal(store.getSnapshot().error, "page2 timeout");
  assert.equal(store.getSnapshot().page, 1);
  assert.equal(store.getSnapshot().resultCount, 1);
  await store.retryError();
  assert.equal(store.getSnapshot().error, null);
  assert.equal(store.getSnapshot().page, 2);
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.name), ["After Retry", "Page 2 OK"]);

  // Page 1 partial warning with 0 results followed by failing retryPage() clears partialWarning, sets error, keeps resultCount === 0
  let p1RetryAttempt = 0;
  const p1PartialStore = createBookStore({
    transport: createFakeTransport(async () => {
      p1RetryAttempt += 1;
      if (p1RetryAttempt === 1) {
        return {
          results: [],
          total_pages: 1,
          has_more: false,
          errors: { libgen: "503" },
        };
      }
      throw new Error("still down");
    }),
    downloadQueue: createFakeDownloadQueue(),
    storage: createFakeStorage(),
    scheduler: createFakeScheduler(),
  });
  await p1PartialStore.search("ghost", 1);
  assert.equal(p1PartialStore.getSnapshot().page, 1);
  assert.equal(p1PartialStore.getSnapshot().resultCount, 0);
  assert.equal(p1PartialStore.getSnapshot().partialEnd, true);
  assert.equal(p1PartialStore.getSnapshot().partialWarning, "Partial results on page 1 — LibGen: 503");
  await p1PartialStore.retryPage();
  assert.equal(p1PartialStore.getSnapshot().partialWarning, "");
  assert.equal(p1PartialStore.getSnapshot().error, "still down");
  assert.equal(p1PartialStore.getSnapshot().resultCount, 0);
  assert.equal(p1PartialStore.getSnapshot().hasMore, false);
}

// Slice 7: decoupled related-author search & enqueueBook delegation
{
  const deferred = new Map();
  const transport = createFakeTransport(({ path }) => {
    const u = new URL(path, "http://local");
    const key = `${u.pathname}?${u.searchParams.get("q")}:${u.searchParams.get("page") || ""}`;
    return new Promise((resolve, reject) => {
      deferred.set(key, { resolve, reject });
    });
  });
  const dq = createFakeDownloadQueue();
  const store = createBookStore({
    transport,
    downloadQueue: dq,
    storage: createFakeStorage(),
    scheduler: createFakeScheduler(),
  });

  // Start main feed search page 1 and related-author search concurrently
  const mainP = store.search("sci-fi", 1);
  const relBookA = { id: "a", source: "libgen", name: "Book A", authors: "Ursula K. Le Guin, Other" };
  const relBookB = { id: "b", source: "zlibrary", name: "Book B", authors: "Octavia Butler" };
  const relP1 = store.loadRelated(relBookA);
  const relP2 = store.loadRelated(relBookB); // supersedes relP1, must NOT affect mainP

  // Resolve stale related search A — must be ignored
  deferred.get("/api/sources/libgen/search?Ursula K. Le Guin:").resolve({
    results: [{ id: "wrong", source: "libgen", name: "Stale Related" }],
  });
  await relP1;
  assert.equal(store.getSnapshot().related.bookId, "b");
  assert.equal(store.getSnapshot().related.loading, true);

  // Resolve current related search B — filters self and caps at 6
  deferred.get("/api/sources/zlibrary/search?Octavia Butler:").resolve({
    results: [
      { id: "b", source: "zlibrary", name: "Book B" },
      ...Array.from({ length: 8 }, (_, i) => ({ id: `r${i}`, source: "zlibrary", name: `Rel ${i}` })),
    ],
  });
  await relP2;
  assert.equal(store.getSnapshot().related.loading, false);
  assert.equal(store.getSnapshot().related.hidden, false);
  assert.equal(store.getSnapshot().related.items.length, 6);
  assert.equal(store.getSnapshot().related.items[0].id, "r0");

  // Main feed search must still complete unaffected!
  assert.equal(store.getSnapshot().loading, true);
  deferred.get("/api/sources/search?sci-fi:1").resolve({
    results: [{ id: "m1", source: "zlibrary", name: "Main Result", authors: "Someone", extension: "epub" }],
    total_pages: 3,
    has_more: true,
  });
  await mainP;
  assert.equal(store.getSnapshot().loading, false);
  assert.equal(store.getSnapshot().hasMore, true);
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.name), ["Main Result"]);

  // Opening a book with no author hides related section
  await store.loadRelated({ id: "no-auth", source: "zlibrary", name: "Anon", authors: "" });
  assert.equal(store.getSnapshot().related.hidden, true);
  assert.deepEqual(store.getSnapshot().related.items, []);

  // resetSession ignores in-flight related search
  const relPending = store.loadRelated({ id: "z", source: "zlibrary", name: "Z", authors: "Author Z" });
  store.resetSession();
  deferred.get("/api/sources/zlibrary/search?Author Z:").resolve({
    results: [{ id: "leak", source: "zlibrary", name: "Should Not Leak" }],
  });
  await relPending;
  assert.equal(store.getSnapshot().related.hidden, true);
  assert.deepEqual(store.getSnapshot().related.items, []);

  // enqueueBook delegates directly to injected downloadQueue
  const item = { id: "42", source: "custom", name: "Custom Book" };
  const job = await store.enqueueBook(item);
  assert.equal(job.status, "queued");
  assert.deepEqual(dq.enqueued, [item]);
}

// 9. Dynamic sources, sorting, and loadRelated filter forwarding
{
  const seenUrls = [];
  const transport = {
    async request(url) {
      seenUrls.push(url);
      return {
        results: [
          { id: "1", source: "zlibrary", name: "Zulu", authors: "A", year: "2020", size: "5 MB", rating: "3.5", extension: "epub" },
          { id: "2", source: "customsrc", name: "Alpha", authors: "A", year: "2024", size: "500 kB", rating: "4.9", extension: "epub" },
          { id: "3", source: "libgen", name: "Middle", authors: "A", year: "2010", size: "10 MB", rating: "4.1", extension: "epub" },
        ],
        total_pages: 1,
        has_more: false,
      };
    },
  };
  const store = createBookStore({ transport, downloadQueue: { enqueue: async (x) => ({ ...x, status: "queued" }) } });
  store.setSources([
    { id: "zlibrary", label: "Z-Library", badge: "z-lib", enabled: true },
    { id: "libgen", label: "LibGen", badge: "LibGen", enabled: true },
    { id: "customsrc", label: "Custom", badge: "Cust", enabled: true },
  ]);
  assert.equal(store.setSource("customsrc", { search: false }), true);
  assert.equal(store.getSnapshot().source, "customsrc");
  store.setExt("epub", { search: false });
  store.setLang("en", { search: false });
  await store.search("test", 1);
  assert.match(seenUrls[0], /\/api\/sources\/customsrc\/search\?q=test/);

  // Sorting reorders rows cleanly and restoring "" returns original server order
  store.setSort("year_desc");
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.id), ["2", "1", "3"]);
  store.setSort("year_asc");
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.id), ["3", "1", "2"]);
  store.setSort("title");
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.id), ["2", "3", "1"]);
  store.setSort("size_asc");
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.id), ["2", "1", "3"]);
  store.setSort("rating");
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.id), ["2", "3", "1"]);
  store.setSort("");
  assert.deepEqual(store.getSnapshot().rows.map((r) => r.id), ["1", "2", "3"]);

  // loadRelated forwards active ext and lang filters
  seenUrls.length = 0;
  await store.loadRelated({ id: "1", source: "zlibrary", name: "Zulu", authors: "Author One, Coauthor" });
  assert.equal(seenUrls.length, 1);
  assert.match(seenUrls[0], /ext=epub/);
  assert.match(seenUrls[0], /lang=en/);
}

console.log("book store tests passed");
