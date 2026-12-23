/* Shared Offline Book Cache — zero-dependency vanilla ESM.
   Centralizes the offline API cache name and save/clear/list helpers.
   Annotations are cached for PDF books just like reflowable books. */

export const API_CACHE_NAME = "bookplate-api-v1";

const BOOK_FILE_ID_RE = /^\/api\/books\/(\d+)\/file$/;

export function offlineFileUrl(book) {
  return book?.ext === "pdf"
    ? `/api/books/${book.id}/file?reader=1`
    : `/api/books/${book.id}/file`;
}

export async function clearOfflineApiCache({ cachesImpl, swController } = {}) {
  const c = cachesImpl !== undefined ? cachesImpl : globalThis.caches;
  const sw = swController !== undefined ? swController : globalThis.navigator?.serviceWorker?.controller;
  try { await c?.delete?.(API_CACHE_NAME); } catch {}
  try { sw?.postMessage?.({ type: "CLEAR_API_CACHE" }); } catch {}
}

export function createOfflineBookCache({ cachesImpl, fetchImpl, swController } = {}) {
  const getCaches = () => (cachesImpl !== undefined ? cachesImpl : globalThis.caches);
  const doFetch = fetchImpl || ((...args) => globalThis.fetch(...args));

  function isSupported() {
    return typeof getCaches()?.open === "function";
  }

  async function listBookIds() {
    if (!isSupported()) return new Set();
    try {
      const cache = await getCaches().open(API_CACHE_NAME);
      const keys = await cache.keys();
      const ids = new Set();
      for (const req of keys) {
        const raw = typeof req === "string" ? req : req?.url;
        if (!raw) continue;
        try {
          const m = BOOK_FILE_ID_RE.exec(new URL(raw, "http://local").pathname);
          if (m) ids.add(+m[1]);
        } catch {}
      }
      return ids;
    } catch {
      return new Set();
    }
  }

  async function saveBook(book) {
    if (!isSupported()) {
      throw new Error("Offline caching is unavailable in this browser context.");
    }
    const cache = await getCaches().open(API_CACHE_NAME);
    const fileUrl = offlineFileUrl(book);
    const [fileRes, metaRes] = await Promise.all([
      doFetch(fileUrl, { credentials: "same-origin" }),
      doFetch(`/api/books/${book.id}`, { credentials: "same-origin" }),
    ]);
    if (!fileRes.ok || fileRes.status !== 200) throw new Error(`HTTP ${fileRes.status}`);
    if (!metaRes.ok || metaRes.status !== 200) throw new Error(`HTTP ${metaRes.status}`);
    await cache.put(fileUrl, fileRes);
    try {
      await cache.put(`/api/books/${book.id}`, metaRes);
    } catch (err) {
      try { await cache.delete(fileUrl); } catch {}
      throw err;
    }
    try {
      const annoRes = await doFetch(`/api/books/${book.id}/annotations`, { credentials: "same-origin" });
      if (annoRes.ok && annoRes.status === 200) {
        await cache.put(`/api/books/${book.id}/annotations`, annoRes);
      }
    } catch {}
  }

  async function clearBook(bookId) {
    if (!isSupported()) return;
    try {
      const cache = await getCaches().open(API_CACHE_NAME);
      await cache.delete(`/api/books/${bookId}/file`);
      await cache.delete(`/api/books/${bookId}/file?reader=1`);
      await cache.delete(`/api/books/${bookId}`);
      await cache.delete(`/api/books/${bookId}/annotations`);
    } catch {}
  }

  function clearApiCache() {
    return clearOfflineApiCache({ cachesImpl, swController });
  }

  return {
    isSupported,
    listBookIds,
    saveBook,
    clearBook,
    clearApiCache,
  };
}
