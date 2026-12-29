/* Headless Book Store — zero-dependency vanilla ESM.
   Owns Book Store search debouncing, sequence-guarded infinite-scroll pagination,
   cross-source deduplication, 3-page empty-skip pause/resume, partial-source
   error warnings & same-page retry, persisted filter state, decoupled
   related-author search, Download Queue delegation, and session reset. */

export const STORE_EXTS = ["epub", "pdf", "mobi", "azw", "azw3", "prc", "fb2", "cbz"];
export const STORE_MAX_EMPTY_SKIPS = 3;
export const STORE_SEARCH_DEBOUNCE_MS = 400;

export const STORE_SOURCES = {
  all: { search: "/api/sources/search", label: "All sources" },
  zlib: { search: "/api/sources/zlibrary/search", queue: "/api/sources/zlibrary/queue", label: "Z-Library", badge: "z-lib" },
  libgen: { search: "/api/sources/libgen/search", queue: "/api/sources/libgen/queue", label: "LibGen", badge: "LibGen" },
};

export const STORE_SORTS = [
  { key: "", label: "Relevance" },
  { key: "year_desc", label: "Year (newest)" },
  { key: "year_asc", label: "Year (oldest)" },
  { key: "title", label: "Title (A–Z)" },
  { key: "size_asc", label: "Smallest file" },
  { key: "size_desc", label: "Largest file" },
  { key: "rating", label: "Highest rated" },
];

const VALID_SORTS = new Set(STORE_SORTS.map((s) => s.key));

export function parseStoreSize(raw) {
  const m = String(raw ?? "").trim().match(/^([\d.]+)\s*(b|kb|mb|gb|tb)$/i);
  if (!m) return null;
  const num = Number(m[1]);
  if (!Number.isFinite(num)) return null;
  const mult = { b: 1, kb: 1e3, mb: 1e6, gb: 1e9, tb: 1e12 }[m[2].toLowerCase()];
  return num * mult;
}

export function sortStoreRows(rows, sortKey) {
  if (!Array.isArray(rows) || !sortKey || !VALID_SORTS.has(sortKey)) {
    return Array.isArray(rows) ? rows.slice() : [];
  }
  const out = rows.slice();
  const numYear = (r) => {
    const n = parseInt(String(r?.year ?? "").trim(), 10);
    return Number.isFinite(n) && n > 0 ? n : null;
  };
  const numRating = (r) => {
    const n = Number(String(r?.rating ?? "").trim());
    return Number.isFinite(n) ? n : null;
  };
  out.sort((a, b) => {
    switch (sortKey) {
      case "year_desc": {
        const ya = numYear(a); const yb = numYear(b);
        if (ya == null && yb == null) return 0;
        if (ya == null) return 1;
        if (yb == null) return -1;
        return yb - ya;
      }
      case "year_asc": {
        const ya = numYear(a); const yb = numYear(b);
        if (ya == null && yb == null) return 0;
        if (ya == null) return 1;
        if (yb == null) return -1;
        return ya - yb;
      }
      case "title":
        return String(a?.name ?? "").localeCompare(String(b?.name ?? ""), undefined, { sensitivity: "base" });
      case "size_asc": {
        const sa = parseStoreSize(a?.size); const sb = parseStoreSize(b?.size);
        if (sa == null && sb == null) return 0;
        if (sa == null) return 1;
        if (sb == null) return -1;
        return sa - sb;
      }
      case "size_desc": {
        const sa = parseStoreSize(a?.size); const sb = parseStoreSize(b?.size);
        if (sa == null && sb == null) return 0;
        if (sa == null) return 1;
        if (sb == null) return -1;
        return sb - sa;
      }
      case "rating": {
        const ra = numRating(a); const rb = numRating(b);
        if (ra == null && rb == null) return 0;
        if (ra == null) return 1;
        if (rb == null) return -1;
        return rb - ra;
      }
      default:
        return 0;
    }
  });
  return out;
}

export function normalizeSourceKey(raw) {
  const s = String(raw ?? "").trim().toLowerCase();
  if (!s) return "";
  if (s === "zlibrary" || s === "zlib") return "zlib";
  return s;
}

export function validateStoreExt(ext) {
  const v = String(ext ?? "").trim().toLowerCase();
  return STORE_EXTS.includes(v) ? v : "";
}

export function rowSource(r, knownSources = STORE_SOURCES) {
  const key = normalizeSourceKey(r && r.source);
  if (key && knownSources && Object.hasOwn(knownSources, key)) return key;
  return "zlib";
}

export function normDedupText(s) {
  return String(s ?? "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
}

export function storeDedupKeys(r) {
  if (!r || typeof r !== "object") return [];
  const keys = [];
  const rid = String(r.id ?? "").trim();
  const src = rowSource(r);
  if (rid) keys.push(`${src}:${rid.toLowerCase()}`);
  const md5 = String(r.md5 ?? "").trim().toLowerCase();
  if (/^[a-f0-9]{32}$/.test(md5)) keys.push(`md5:${md5}`);
  else if (/^[a-f0-9]{32}$/i.test(rid)) keys.push(`md5:${rid.toLowerCase()}`);
  const title = normDedupText(r.name);
  if (title) {
    const firstAuthor = normDedupText(String(r.authors ?? "").split(",", 1)[0]);
    const ext = String(r.extension ?? "").trim().toLowerCase();
    keys.push(`meta:${title}|${firstAuthor}|${ext}`);
  }
  return keys;
}

export function filterNewStoreRows(rows, seenSet) {
  if (!Array.isArray(rows)) return [];
  const fresh = [];
  for (const r of rows) {
    if (!r || typeof r !== "object") continue;
    const keys = storeDedupKeys(r);
    const dup = keys.some((k) => seenSet.has(k));
    for (const k of keys) seenSet.add(k);
    if (dup) continue;
    fresh.push(r);
  }
  return fresh;
}

export function normalizeTotalPages(totalPages) {
  return Number.isInteger(totalPages) && totalPages >= 1 ? totalPages : null;
}

export function formatStoreStatus({
  query,
  loading,
  loadingPage,
  page,
  totalPages,
  resultCount,
  hasMore,
}) {
  if (!String(query ?? "").trim()) return "";
  if (loading) {
    if (page === 0) return "Searching…";
    const nextPage = loadingPage || page + 1;
    return `${resultCount} result${resultCount === 1 ? "" : "s"} · Loading page ${nextPage}…`;
  }
  if (page > 0) {
    if (resultCount === 0 && !hasMore) return "";
    const totalSuffix = totalPages && page <= totalPages ? ` of ${totalPages}` : "";
    return `${resultCount} result${resultCount === 1 ? "" : "s"} · Page ${page}${totalSuffix}`;
  }
  return "";
}

export function formatPartialErrors(errors, page, sourcesMap = STORE_SOURCES) {
  if (!errors || typeof errors !== "object") return "";
  const entries = Object.entries(errors);
  if (!entries.length) return "";
  const msgs = entries.map(([k, v]) => {
    const label = k === "zlibrary"
      ? "Z-Library"
      : (sourcesMap && Object.hasOwn(sourcesMap, k) ? sourcesMap[k]?.label : k) || k;
    return `${label}: ${v}`;
  });
  return `Partial results on page ${page} — ${msgs.join(" · ")}`;
}

const STORAGE_KEYS = {
  source: "findSource",
  ext: "storeExt",
  lang: "storeLang",
  sort: "storeSort",
};

function validateSort(s) {
  const v = String(s ?? "");
  return VALID_SORTS.has(v) ? v : "";
}

function defaultStorage() {
  return {
    get: () => null,
    set: () => {},
    remove: () => {},
  };
}

export function createBookStore({
  transport,
  downloadQueue,
  storage = defaultStorage(),
  scheduler = {
    setTimeout: (...args) => globalThis.setTimeout(...args),
    clearTimeout: (id) => globalThis.clearTimeout(id),
  },
  sources = STORE_SOURCES,
  debounceMs = STORE_SEARCH_DEBOUNCE_MS,
  isActive = () => true,
} = {}) {
  if (!transport || typeof transport.request !== "function") {
    throw new TypeError("createBookStore requires a transport with request()");
  }

  let sourceMap = { ...STORE_SOURCES, ...sources };
  let validSources = new Set(Object.keys(sourceMap));

  function validateSource(s) {
    const key = normalizeSourceKey(s);
    if (key === "all") return "all";
    return validSources.has(key) ? key : "all";
  }

  let source = validateSource(storage.get(STORAGE_KEYS.source));
  let ext = validateStoreExt(storage.get(STORAGE_KEYS.ext) || "");
  let lang = String(storage.get(STORAGE_KEYS.lang) || "");
  let sort = validateSort(storage.get(STORAGE_KEYS.sort) || "");

  let debounceTimer = null;
  let searchSeq = 0;
  let relatedSearchSeq = 0;
  let feedVersion = 0;
  let query = "";
  let page = 0;
  let totalPages = null;
  let hasMore = false;
  let loading = false;
  let loadingPage = 0;
  let seenKeys = new Set();
  let rows = [];
  let emptyStreak = 0;
  let pausedEmpty = false;
  let partialEnd = false;
  let partialWarning = "";
  let error = null;
  let restoreFocus = null;
  let related = { bookId: null, author: "", loading: false, items: [], hidden: true };

  const listeners = new Set();

  function getSnapshot() {
    const resultCount = rows.length;
    return {
      source,
      ext,
      lang,
      sort,
      feedVersion,
      query,
      page,
      totalPages,
      hasMore,
      loading,
      loadingPage,
      rows: sortStoreRows(rows, sort),
      resultCount,
      emptyStreak,
      pausedEmpty,
      partialEnd,
      partialWarning,
      error,
      statusText: formatStoreStatus({
        query,
        loading,
        loadingPage,
        page,
        totalPages,
        resultCount,
        hasMore,
      }),
      restoreFocus,
      related: { ...related, items: related.items.slice() },
    };
  }

  function notify() {
    const snap = getSnapshot();
    for (const fn of listeners) fn(snap);
  }

  function subscribe(fn) {
    listeners.add(fn);
    return () => listeners.delete(fn);
  }

  function cancelDebounce() {
    if (debounceTimer !== null) {
      scheduler.clearTimeout(debounceTimer);
      debounceTimer = null;
    }
  }

  function resetFeedInternal({ clearQuery = false } = {}) {
    cancelDebounce();
    searchSeq += 1;
    feedVersion += 1;
    page = 0;
    totalPages = null;
    hasMore = false;
    loading = false;
    loadingPage = 0;
    seenKeys.clear();
    rows = [];
    emptyStreak = 0;
    pausedEmpty = false;
    partialEnd = false;
    partialWarning = "";
    error = null;
    restoreFocus = null;
    if (clearQuery) query = "";
  }

  function reset(opts = {}) {
    resetFeedInternal(opts);
    notify();
  }

  function buildSearchUrl(q, p) {
    const base = sourceMap[source]?.search || STORE_SOURCES.all.search;
    return `${base}?q=${encodeURIComponent(q)}&page=${p}`
      + (ext ? `&ext=${encodeURIComponent(ext)}` : "")
      + (lang ? `&lang=${encodeURIComponent(lang)}` : "");
  }

  async function search(q, nextPage = 1, { retrySamePage = false } = {}) {
    const rawQ = String(q ?? "");
    let seq;
    if (nextPage === 1 && !retrySamePage) {
      cancelDebounce();
      if (!rawQ.trim()) {
        reset({ clearQuery: true });
        return;
      }
      const savedFocus = restoreFocus;
      resetFeedInternal({ clearQuery: false });
      restoreFocus = savedFocus;
      query = rawQ;
      seq = searchSeq;
      loading = true;
      loadingPage = 1;
      notify();
    } else {
      if (loading || !query.trim() || (!hasMore && !retrySamePage)) return;
      seq = searchSeq;
      loading = true;
      loadingPage = nextPage;
      error = null;
      pausedEmpty = false;
      partialEnd = false;
      notify();
    }

    try {
      const res = await transport.request(buildSearchUrl(query, nextPage));
      if (seq !== searchSeq) return;
      page = nextPage;
      totalPages = normalizeTotalPages(res?.total_pages);
      hasMore = Boolean(res?.has_more);
      loading = false;
      loadingPage = 0;
      const warnText = formatPartialErrors(res?.errors, nextPage, sourceMap);
      partialWarning = warnText;
      partialEnd = Boolean(warnText && !hasMore);
      const fresh = filterNewStoreRows(res?.results, seenKeys);
      if (fresh.length > 0) {
        emptyStreak = 0;
        rows = rows.concat(fresh);
      } else {
        emptyStreak += 1;
      }
      if (fresh.length === 0 && hasMore) {
        if (!isActive()) {
          notify();
          return;
        }
        if (emptyStreak < STORE_MAX_EMPTY_SKIPS) {
          notify();
          await search(query, nextPage + 1);
          return;
        }
        pausedEmpty = true;
        if (restoreFocus === "row") restoreFocus = "footer";
      }
      if (partialEnd && restoreFocus === "row") restoreFocus = "footer";
      notify();
    } catch (err) {
      if (seq !== searchSeq) return;
      loading = false;
      loadingPage = 0;
      if (nextPage === 1 && rows.length === 0) {
        hasMore = false;
        partialWarning = "";
        error = err?.message || "Search failed";
      } else {
        error = err?.message || "Failed to load more results";
      }
      if (restoreFocus === "row") restoreFocus = "footer";
      notify();
    }
  }

  function searchDebounced(q) {
    cancelDebounce();
    debounceTimer = scheduler.setTimeout(() => {
      debounceTimer = null;
      return search(q, 1);
    }, debounceMs);
  }

  function setSources(list) {
    if (!Array.isArray(list)) return;
    const nextMap = { all: { ...STORE_SOURCES.all } };
    for (const item of list) {
      if (!item || !item.id) continue;
      const key = normalizeSourceKey(item.id);
      const apiId = encodeURIComponent(item.id);
      nextMap[key] = {
        id: item.id,
        search: `/api/sources/${apiId}/search`,
        queue: `/api/sources/${apiId}/queue`,
        label: item.label || item.id,
        badge: item.badge || item.label || item.id,
        enabled: Boolean(item.enabled),
        has_quota: Boolean(item.has_quota),
        status: item.status || "",
      };
    }
    sourceMap = nextMap;
    validSources = new Set(Object.keys(nextMap));
    if (!validSources.has(source)) {
      source = "all";
    }
    notify();
  }

  function setSource(s, { search: shouldSearch = true, persist = true, query: qOverride } = {}) {
    const key = normalizeSourceKey(s);
    if (!validSources.has(key) || source === key) return false;
    source = key;
    if (persist) storage.set(STORAGE_KEYS.source, key);
    resetFeedInternal({ clearQuery: false });
    notify();
    const effectiveQuery = qOverride !== undefined ? String(qOverride) : query;
    if (shouldSearch && effectiveQuery.trim()) {
      search(effectiveQuery, 1);
    }
    return true;
  }

  function setSort(nextSort, { persist = true } = {}) {
    const v = validateSort(nextSort);
    if (sort === v) return false;
    sort = v;
    if (persist) storage.set(STORAGE_KEYS.sort, v);
    feedVersion += 1;
    notify();
    return true;
  }

  function setExt(nextExt, { search: shouldSearch = true, persist = true, query: qOverride } = {}) {
    const v = validateStoreExt(nextExt);
    if (ext === v) return false;
    ext = v;
    if (persist) storage.set(STORAGE_KEYS.ext, v);
    notify();
    const effectiveQuery = qOverride !== undefined ? String(qOverride) : query;
    if (shouldSearch && effectiveQuery.trim()) {
      search(effectiveQuery, 1);
    }
    return true;
  }

  function setLang(nextLang, { search: shouldSearch = true, persist = true, query: qOverride } = {}) {
    const v = String(nextLang ?? "");
    if (lang === v) return false;
    lang = v;
    if (persist) storage.set(STORAGE_KEYS.lang, v);
    notify();
    const effectiveQuery = qOverride !== undefined ? String(qOverride) : query;
    if (shouldSearch && effectiveQuery.trim()) {
      search(effectiveQuery, 1);
    }
    return true;
  }

  function loadNextPage() {
    if (!hasMore || loading || pausedEmpty || error || partialEnd || !query.trim()) {
      return Promise.resolve();
    }
    return search(query, page + 1);
  }

  function retryError() {
    error = null;
    restoreFocus = "row";
    return search(query, page === 0 ? 1 : page + 1);
  }

  function retryPage() {
    partialEnd = false;
    restoreFocus = "row";
    return search(query, page, { retrySamePage: true });
  }

  function continueAfterEmptyPause() {
    emptyStreak = 0;
    pausedEmpty = false;
    restoreFocus = "row";
    return search(query, page + 1);
  }

  function clearWarning() {
    if (!partialWarning) return;
    partialWarning = "";
    notify();
  }

  function clearRestoreFocus() {
    restoreFocus = null;
  }

  function clearRelated() {
    relatedSearchSeq += 1;
    related = { bookId: null, author: "", loading: false, items: [], hidden: true };
    notify();
  }

  async function loadRelated(book) {
    if (!book || typeof book !== "object") {
      clearRelated();
      return [];
    }
    const author = String(book.authors || "").split(",")[0].trim();
    if (!author) {
      relatedSearchSeq += 1;
      related = { bookId: book.id ?? null, author: "", loading: false, items: [], hidden: true };
      notify();
      return [];
    }
    const seq = ++relatedSearchSeq;
    related = { bookId: book.id ?? null, author, loading: true, items: [], hidden: false };
    notify();
    try {
      const searchUrl = sourceMap[rowSource(book, sourceMap)]?.search || STORE_SOURCES.zlib.search;
      const filterSuffix = (ext ? `&ext=${encodeURIComponent(ext)}` : "")
        + (lang ? `&lang=${encodeURIComponent(lang)}` : "");
      const res = await transport.request(`${searchUrl}?q=${encodeURIComponent(author)}${filterSuffix}`);
      if (seq !== relatedSearchSeq) return null;
      const list = Array.isArray(res?.results) ? res.results : [];
      const rel = list.filter((b) => b && b.id !== book.id).slice(0, 6);
      related = {
        bookId: book.id ?? null,
        author,
        loading: false,
        items: rel,
        hidden: rel.length === 0,
      };
      notify();
      return rel;
    } catch {
      if (seq !== relatedSearchSeq) return null;
      related = { bookId: book.id ?? null, author, loading: false, items: [], hidden: true };
      notify();
      return [];
    }
  }

  function enqueueBook(item) {
    if (!downloadQueue || typeof downloadQueue.enqueue !== "function") {
      throw new TypeError("Book Store enqueueBook requires a downloadQueue with enqueue()");
    }
    return downloadQueue.enqueue(item);
  }

  function resetSession() {
    storage.remove(STORAGE_KEYS.source);
    storage.remove(STORAGE_KEYS.ext);
    storage.remove(STORAGE_KEYS.lang);
    storage.remove(STORAGE_KEYS.sort);
    source = "all";
    ext = "";
    lang = "";
    sort = "";
    relatedSearchSeq += 1;
    related = { bookId: null, author: "", loading: false, items: [], hidden: true };
    resetFeedInternal({ clearQuery: true });
    notify();
  }

  return {
    getSnapshot,
    subscribe,
    setSources,
    setSource,
    setExt,
    setLang,
    setSort,
    search,
    searchDebounced,
    loadNextPage,
    retryError,
    retryPage,
    continueAfterEmptyPause,
    clearWarning,
    clearRestoreFocus,
    cancelDebounce,
    reset,
    loadRelated,
    clearRelated,
    enqueueBook,
    resetSession,
  };
}
