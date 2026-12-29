/* Headless Reader Progress — zero-dependency vanilla ESM.
   Owns debounced progress PUTs, transient error retries, server clock-offset
   anchoring, skew-proof newer-of resume comparison, and deep-link suppression
   over injected transport, storage, and clock adapters. */

export function parseServerTimestamp(ts) {
  if (!ts) return 0;
  const s = String(ts).trim().replace(" ", "T");
  const normalized = /(?:Z|[+-]\d\d:\d\d)$/i.test(s) ? s : `${s}Z`;
  const ms = Date.parse(normalized);
  return Number.isFinite(ms) ? ms : 0;
}

export function resolveResumeLocation({ bookProgressCfi, bookProgressAt, storage, progressKey }) {
  const off = Number(storage?.get?.(`${progressKey}-off`) || 0) || 0;
  const localT = (Number(storage?.get?.(`${progressKey}-t`) || 0) || 0) + off;
  const serverT = parseServerTimestamp(bookProgressAt);
  const localCfi = storage?.get?.(progressKey) || null;
  const serverCfi = bookProgressCfi || null;
  return serverT >= localT ? (serverCfi || localCfi) : (localCfi || serverCfi);
}

const DEFAULT_CLOCK = {
  now: () => Date.now(),
  setTimeout: (fn, delay) => globalThis.setTimeout(fn, delay),
  clearTimeout: (id) => globalThis.clearTimeout(id),
};

export function createReaderProgress({
  bookId,
  transport,
  storage,
  clock = DEFAULT_CLOCK,
  outbox = null,
  onStatus = null,
  debounceMs = 2000,
  retryMs = 2000,
  deepLinkReleaseMs = 600,
  maxGapMs = 15 * 60 * 1000,
} = {}) {
  const progressKey = `progress-${bookId}`;
  let putTimer = null;
  let deepLinkTimer = null;
  let pendingPos = null;
  let inFlightFlush = null;
  let inFlightPos = null;
  let suppressProgressSave = false;
  let disposed = false;
  let lastActiveMs = null;
  let sessionMinutesAcc = 0;

  function accumulateSession(nowMs) {
    if (lastActiveMs !== null && nowMs > lastActiveMs) {
      const gap = Math.min(nowMs - lastActiveMs, maxGapMs);
      sessionMinutesAcc += gap / 60000;
    }
    lastActiveMs = nowMs;
  }

  function roundMin(n) {
    if (!Number.isFinite(n) || n <= 0) return 0;
    return Math.round(n * 100) / 100;
  }

  function clearPutTimer() {
    if (putTimer !== null) {
      clock.clearTimeout(putTimer);
      putTimer = null;
    }
  }

  function clearDeepLinkTimer() {
    if (deepLinkTimer !== null) {
      clock.clearTimeout(deepLinkTimer);
      deepLinkTimer = null;
    }
  }

  function resolveResume({ progressCfi, progressAt } = {}) {
    return resolveResumeLocation({
      bookProgressCfi: progressCfi,
      bookProgressAt: progressAt,
      storage,
      progressKey,
    });
  }

  function beginDeepLink() {
    clearDeepLinkTimer();
    suppressProgressSave = true;
  }

  function endDeepLink({ jumped = false } = {}) {
    clearDeepLinkTimer();
    if (!jumped) {
      suppressProgressSave = false;
      return;
    }
    if (disposed) return;
    deepLinkTimer = clock.setTimeout(() => {
      deepLinkTimer = null;
      suppressProgressSave = false;
    }, deepLinkReleaseMs);
  }

  function isSuppressed() {
    return suppressProgressSave;
  }

  function flush() {
    clearPutTimer();
    if (!pendingPos) return inFlightFlush || Promise.resolve(false);
    if (inFlightFlush && inFlightPos === pendingPos) return inFlightFlush;
    if (inFlightFlush) {
      return inFlightFlush.then(() => (!disposed && pendingPos ? flush() : false));
    }
    const pos = pendingPos;
    inFlightPos = pos;
    const sentMin = outbox ? roundMin(sessionMinutesAcc) : 0;
    const payload = outbox
      ? {
          cfi: pos.cfi,
          pct: pos.pct,
          client_ts: pos.clientTs,
          ...(sentMin > 0 ? { session_minutes: sentMin } : {}),
        }
      : pos;
    const p = (async () => {
      try {
        const data = await transport.request(`/api/books/${bookId}/progress`, {
          method: "PUT",
          json: payload,
          keepalive: true,
        });
        if (outbox) {
          sessionMinutesAcc = Math.max(0, sessionMinutesAcc - sentMin);
          await outbox.clearProgress?.(bookId, {
            sentSessionMinutes: sentMin,
            sentClientTs: pos.clientTs,
          });
          onStatus?.("");
        }
        if (pendingPos === pos) pendingPos = null;
        const serverMs = parseServerTimestamp(data?.updated_at);
        if (serverMs) {
          storage?.set?.(`${progressKey}-off`, String(serverMs - clock.now()));
        }
        return true;
      } catch (err) {
        const status = err?.status;
        if (typeof status === "number" && status >= 400 && status < 500) {
          if (pendingPos === pos) pendingPos = null;
          return false;
        }
        if (outbox) {
          sessionMinutesAcc = Math.max(0, sessionMinutesAcc - sentMin);
          await outbox.enqueue({
            op: "progress",
            bookId,
            cfi: pos.cfi,
            pct: pos.pct,
            clientTs: pos.clientTs,
            sessionMinutes: sentMin,
          });
          if (pendingPos === pos) pendingPos = null;
          onStatus?.("Saved offline — will sync");
          if (!disposed) {
            clearPutTimer();
            putTimer = clock.setTimeout(() => {
              outbox.drain?.({ transport }).catch(() => {});
            }, retryMs);
          }
          return false;
        }
        if (!disposed && pendingPos === pos) {
          clearPutTimer();
          putTimer = clock.setTimeout(() => {
            flush();
          }, retryMs);
        }
        return false;
      } finally {
        if (inFlightFlush === p) {
          inFlightFlush = null;
          inFlightPos = null;
        }
      }
    })();
    inFlightFlush = p;
    return p;
  }

  function recordLocation({ cfi, pct }) {
    if (suppressProgressSave) return false;
    const nowMs = clock.now();
    storage?.set?.(progressKey, cfi);
    storage?.set?.(`${progressKey}-pct`, String(pct));
    storage?.set?.(`${progressKey}-t`, String(nowMs));
    if (outbox) {
      accumulateSession(nowMs);
      pendingPos = { cfi, pct, clientTs: new Date(nowMs).toISOString() };
    } else {
      pendingPos = { cfi, pct };
    }
    clearPutTimer();
    if (!disposed) {
      putTimer = clock.setTimeout(() => {
        flush();
      }, debounceMs);
    }
    return true;
  }

  function dispose() {
    disposed = true;
    clearPutTimer();
    clearDeepLinkTimer();
  }

  return {
    progressKey,
    resolveResume,
    beginDeepLink,
    endDeepLink,
    isSuppressed,
    recordLocation,
    flush,
    dispose,
  };
}
