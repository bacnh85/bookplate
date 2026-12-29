/* Shared Offline Book Cache & IndexedDB Sync Outbox — zero-dependency vanilla ESM.
   Centralizes the offline API cache name, save/clear/list helpers, and the
   durable outbox for offline progress, sessions, annotations, and bookmarks. */

export const API_CACHE_NAME = "bookplate-api-v1";
export const OUTBOX_DB_NAME = "bookplate-outbox-v1";
export const OUTBOX_STORE_NAME = "ops";

const BOOK_FILE_ID_RE = /^\/api\/books\/(\d+)\/file$/;

export function generateClientId() {
  if (typeof globalThis.crypto?.randomUUID === "function") {
    return globalThis.crypto.randomUUID();
  }
  return `cid-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

function parseTsMs(ts) {
  if (!ts) return 0;
  const s = String(ts).trim().replace(" ", "T");
  const normalized = /(?:Z|[+-]\d\d:\d\d)$/i.test(s) ? s : `${s}Z`;
  const ms = Date.parse(normalized);
  return Number.isFinite(ms) ? ms : 0;
}

function roundMinutes(n) {
  const v = Number(n);
  if (!Number.isFinite(v) || v <= 0) return 0;
  return Math.round(v * 100) / 100;
}

export function tempAnnotationId(clientId) {
  let h = 0;
  const s = String(clientId || "");
  for (let i = 0; i < s.length; i++) {
    h = ((h << 5) - h + s.charCodeAt(i)) | 0;
  }
  return -(Math.abs(h) || 1);
}

export function isTransientError(err, { includeAuth = false } = {}) {
  const s = err?.status;
  if (typeof s !== "number") return true;
  if (includeAuth && s === 401) return true;
  return s === 408 || s === 429 || s >= 500;
}

export function offlineFileUrl(book) {
  return book?.ext === "pdf"
    ? `/api/books/${book.id}/file?reader=1`
    : `/api/books/${book.id}/file`;
}

export function offlineCoverUrl(book) {
  if (!book?.cover_ext) return null;
  return `/api/books/${book.id}/cover?v=${book.cover_v ?? 0}`;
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

  async function tryCacheGet(cache, url) {
    try {
      const res = await doFetch(url, { credentials: "same-origin" });
      if (res.ok && res.status === 200) {
        await cache.put(url, res);
      }
    } catch {}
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
    const optionalUrls = [
      `/api/books/${book.id}/annotations`,
      `/api/books/${book.id}/annotations?include_shared=1`,
    ];
    const coverUrl = offlineCoverUrl(book);
    if (coverUrl) optionalUrls.push(coverUrl);
    await Promise.all(optionalUrls.map((u) => tryCacheGet(cache, u)));
  }

  async function clearBook(bookId) {
    if (!isSupported()) return;
    try {
      const cache = await getCaches().open(API_CACHE_NAME);
      await cache.delete(`/api/books/${bookId}/file`);
      await cache.delete(`/api/books/${bookId}/file?reader=1`);
      await cache.delete(`/api/books/${bookId}`);
      await cache.delete(`/api/books/${bookId}/annotations`);
      await cache.delete(`/api/books/${bookId}/annotations?include_shared=1`);
      const coverPrefix = `/api/books/${bookId}/cover`;
      const keys = await cache.keys();
      for (const req of keys) {
        const raw = typeof req === "string" ? req : req?.url;
        if (!raw) continue;
        try {
          if (new URL(raw, "http://local").pathname === coverPrefix) {
            await cache.delete(req);
          }
        } catch {}
      }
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

function makeMemoryOutboxStore() {
  const map = new Map();
  return {
    async getAll() {
      return [...map.values()].map((v) => ({ ...v }));
    },
    async put(item) {
      map.set(item.key, { ...item });
    },
    async delete(key) {
      map.delete(key);
    },
    async clear() {
      map.clear();
    },
  };
}

function openIndexedDbStore(idb, dbName) {
  let dbPromise = null;
  const getDb = () => {
    if (!dbPromise) {
      dbPromise = new Promise((resolve, reject) => {
        try {
          const req = idb.open(dbName, 1);
          req.onupgradeneeded = (e) => {
            const db = e.target.result;
            if (!db.objectStoreNames.contains(OUTBOX_STORE_NAME)) {
              db.createObjectStore(OUTBOX_STORE_NAME, { keyPath: "key" });
            }
          };
          req.onsuccess = (e) => resolve(e.target.result);
          req.onerror = (e) => reject(e.target.error || new Error("IndexedDB open failed"));
        } catch (err) {
          reject(err);
        }
      });
    }
    return dbPromise;
  };
  const run = async (mode, fn) => {
    const db = await getDb();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(OUTBOX_STORE_NAME, mode);
      const store = tx.objectStore(OUTBOX_STORE_NAME);
      const req = fn(store);
      let result;
      req.onsuccess = (e) => { result = e.target.result; };
      req.onerror = (e) => reject(e.target.error || new Error("IndexedDB request failed"));
      tx.oncomplete = () => resolve(result);
      tx.onerror = (e) => reject(e.target?.error || new Error("IndexedDB transaction failed"));
    });
  };
  return {
    getAll: async () => (await run("readonly", (s) => s.getAll())) || [],
    put: async (item) => { await run("readwrite", (s) => s.put(item)); },
    delete: async (key) => { await run("readwrite", (s) => s.delete(key)); },
    clear: async () => { await run("readwrite", (s) => s.clear()); },
  };
}

export function createOfflineOutbox({ indexedDBImpl, dbName = OUTBOX_DB_NAME } = {}) {
  const idb = indexedDBImpl !== undefined ? indexedDBImpl : globalThis.indexedDB;
  let store = idb && typeof idb.open === "function"
    ? openIndexedDbStore(idb, dbName)
    : makeMemoryOutboxStore();
  let fallbackUsed = false;
  let seqCounter = Date.now() * 1000;
  let opChain = Promise.resolve();
  let inFlightDrain = null;

  const nextSeq = () => ++seqCounter;

  async function withStore(fn) {
    try {
      return await fn(store);
    } catch {
      if (!fallbackUsed) {
        fallbackUsed = true;
        store = makeMemoryOutboxStore();
        return fn(store);
      }
      return undefined;
    }
  }

  function serialize(fn) {
    const next = opChain.then(fn, fn);
    opChain = next.catch(() => {});
    return next;
  }

  async function getAllSorted() {
    const rows = (await withStore((s) => s.getAll())) || [];
    return rows.sort((a, b) => (a.seq || 0) - (b.seq || 0));
  }

  function enqueue(rawOp) {
    return serialize(async () => {
      const clientTs = rawOp.clientTs || new Date().toISOString();
      const rows = await getAllSorted();
      const byKey = new Map(rows.map((r) => [r.key, r]));

      if (rawOp.op === "progress") {
        const bookId = Number(rawOp.bookId);
        const key = `progress:${bookId}`;
        const prev = byKey.get(key);
        const addMin = roundMinutes(rawOp.sessionMinutes);
        if (prev) {
          const useIncoming = parseTsMs(clientTs) >= parseTsMs(prev.clientTs);
          await withStore((s) => s.put({
            key,
            seq: prev.seq,
            op: "progress",
            bookId,
            cfi: useIncoming ? (rawOp.cfi ?? "") : prev.cfi,
            pct: useIncoming ? rawOp.pct : prev.pct,
            clientTs: useIncoming ? clientTs : prev.clientTs,
            sessionMinutes: roundMinutes((prev.sessionMinutes || 0) + addMin),
          }));
        } else {
          await withStore((s) => s.put({
            key,
            seq: nextSeq(),
            op: "progress",
            bookId,
            cfi: rawOp.cfi ?? "",
            pct: rawOp.pct,
            clientTs,
            sessionMinutes: addMin,
          }));
        }
        return key;
      }

      if (rawOp.op === "annotation_create") {
        const clientId = rawOp.clientId || generateClientId();
        const key = `anno-create:${clientId}`;
        const existing = byKey.get(key);
        await withStore((s) => s.put({
          key,
          seq: existing ? existing.seq : nextSeq(),
          op: "annotation_create",
          bookId: Number(rawOp.bookId),
          clientId,
          clientTs,
          payload: { ...(rawOp.payload || {}) },
        }));
        return clientId;
      }

      if (rawOp.op === "annotation_update") {
        const createKey = rawOp.clientId ? `anno-create:${rawOp.clientId}` : null;
        if (createKey && byKey.has(createKey)) {
          const existing = byKey.get(createKey);
          const useIncoming = parseTsMs(clientTs) >= parseTsMs(existing.clientTs);
          await withStore((s) => s.put({
            ...existing,
            clientTs: useIncoming ? clientTs : existing.clientTs,
            payload: useIncoming
              ? { ...existing.payload, ...(rawOp.patch || {}) }
              : { ...(rawOp.patch || {}), ...existing.payload },
          }));
          return createKey;
        }
        if (rawOp.annotationId == null) return null;
        const key = `anno-update:${rawOp.annotationId}`;
        const existing = byKey.get(key);
        const useIncoming = !existing || parseTsMs(clientTs) >= parseTsMs(existing.clientTs);
        await withStore((s) => s.put({
          key,
          seq: existing ? existing.seq : nextSeq(),
          op: "annotation_update",
          bookId: Number(rawOp.bookId),
          annotationId: Number(rawOp.annotationId),
          clientId: rawOp.clientId || null,
          clientTs: useIncoming ? clientTs : existing.clientTs,
          patch: existing
            ? (useIncoming ? { ...existing.patch, ...(rawOp.patch || {}) } : { ...(rawOp.patch || {}), ...existing.patch })
            : { ...(rawOp.patch || {}) },
        }));
        return key;
      }

      if (rawOp.op === "annotation_delete") {
        const createKey = rawOp.clientId ? `anno-create:${rawOp.clientId}` : null;
        if (createKey && byKey.has(createKey)) {
          await withStore((s) => s.delete(createKey));
          return null;
        }
        if (rawOp.annotationId == null) return null;
        await withStore((s) => s.delete(`anno-update:${rawOp.annotationId}`));
        const key = `anno-delete:${rawOp.annotationId}`;
        await withStore((s) => s.put({
          key,
          seq: nextSeq(),
          op: "annotation_delete",
          bookId: Number(rawOp.bookId),
          annotationId: Number(rawOp.annotationId),
          clientId: rawOp.clientId || null,
          clientTs,
        }));
        return key;
      }
      return null;
    });
  }

  function clearProgress(bookId, { sentSessionMinutes = 0, sentClientTs = null } = {}) {
    return serialize(async () => {
      const key = `progress:${Number(bookId)}`;
      const rows = await getAllSorted();
      const prev = rows.find((r) => r.key === key);
      if (!prev) return;
      const isNewer = sentClientTs && parseTsMs(prev.clientTs) > parseTsMs(sentClientTs);
      const remMin = roundMinutes((prev.sessionMinutes || 0) - roundMinutes(sentSessionMinutes));
      if (!isNewer && remMin <= 0) {
        await withStore((s) => s.delete(key));
      } else {
        await withStore((s) => s.put({
          ...prev,
          sessionMinutes: remMin,
        }));
      }
    });
  }

  function list() {
    return serialize(() => getAllSorted());
  }

  async function pendingCount() {
    const rows = await list();
    return rows.length;
  }

  async function applyPendingAnnotations(bookId, serverItems = []) {
    const targetBookId = Number(bookId);
    const ops = await list();
    const deletedIds = new Set();
    const patchesById = new Map();
    const creates = [];
    for (const op of ops) {
      if (Number(op.bookId) !== targetBookId) continue;
      if (op.op === "annotation_delete" && op.annotationId != null) {
        deletedIds.add(Number(op.annotationId));
      } else if (op.op === "annotation_update" && op.annotationId != null) {
        patchesById.set(Number(op.annotationId), { ...(patchesById.get(Number(op.annotationId)) || {}), ...op.patch });
      } else if (op.op === "annotation_create") {
        creates.push({
          id: tempAnnotationId(op.clientId),
          _clientId: op.clientId,
          _offlinePending: true,
          book_id: targetBookId,
          is_own: true,
          cfi: op.payload.cfi || "",
          text: op.payload.text || "",
          note: op.payload.note || "",
          color: op.payload.color || "yellow",
          kind: op.payload.kind || "highlight",
          shared: op.payload.shared ? 1 : 0,
          tags: op.payload.tags || "",
          created_at: op.clientTs,
        });
      }
    }
    const merged = [];
    for (const item of serverItems) {
      if (deletedIds.has(Number(item.id))) continue;
      const patch = patchesById.get(Number(item.id));
      merged.push(patch ? { ...item, ...patch, _offlinePending: true } : item);
    }
    return [...merged, ...creates];
  }

  function drain({ transport } = {}) {
    if (!transport || typeof transport.request !== "function") {
      return Promise.resolve({ synced: 0, remaining: 0, stopped: false, idMap: {} });
    }
    if (inFlightDrain) return inFlightDrain;
    const p = (async () => {
      const items = await list();
      const clientIdMap = new Map();
      let synced = 0;
      let stopped = false;

      for (const item of items) {
        try {
          if (item.op === "annotation_create") {
            const res = await transport.request(`/api/books/${item.bookId}/annotations`, {
              method: "POST",
              json: {
                ...item.payload,
                client_id: item.clientId,
                client_ts: item.clientTs,
              },
            });
            if (res?.id != null) clientIdMap.set(item.clientId, res.id);
            await serialize(() => withStore((s) => s.delete(item.key)));
            synced++;
          } else if (item.op === "annotation_update") {
            const aid = item.annotationId ?? clientIdMap.get(item.clientId);
            if (aid == null) {
              await serialize(() => withStore((s) => s.delete(item.key)));
              continue;
            }
            await transport.request(`/api/annotations/${aid}`, {
              method: "PATCH",
              json: { ...item.patch, client_ts: item.clientTs },
            });
            await serialize(() => withStore((s) => s.delete(item.key)));
            synced++;
          } else if (item.op === "annotation_delete") {
            const aid = item.annotationId ?? clientIdMap.get(item.clientId);
            if (aid == null) {
              await serialize(() => withStore((s) => s.delete(item.key)));
              continue;
            }
            const qs = item.clientTs ? `?client_ts=${encodeURIComponent(item.clientTs)}` : "";
            await transport.request(`/api/annotations/${aid}${qs}`, { method: "DELETE" });
            await serialize(() => withStore((s) => s.delete(item.key)));
            synced++;
          } else if (item.op === "progress") {
            const body = {
              cfi: item.cfi ?? "",
              pct: item.pct,
              client_ts: item.clientTs,
            };
            if (item.sessionMinutes > 0) body.session_minutes = item.sessionMinutes;
            await transport.request(`/api/books/${item.bookId}/progress`, {
              method: "PUT",
              json: body,
              keepalive: true,
            });
            await clearProgress(item.bookId, {
              sentSessionMinutes: item.sessionMinutes || 0,
              sentClientTs: item.clientTs,
            });
            synced++;
          }
        } catch (err) {
          if (isTransientError(err, { includeAuth: true })) {
            stopped = true;
            break;
          }
          // Permanent 4xx (e.g. deleted book/annotation, invalid payload): drop item
          await serialize(() => withStore((s) => s.delete(item.key)));
        }
      }
      const remaining = await pendingCount();
      return {
        synced,
        remaining,
        stopped,
        idMap: Object.fromEntries(clientIdMap.entries()),
      };
    })().finally(() => {
      if (inFlightDrain === p) inFlightDrain = null;
    });
    inFlightDrain = p;
    return p;
  }

  return {
    enqueue,
    clearProgress,
    list,
    pendingCount,
    applyPendingAnnotations,
    drain,
  };
}
