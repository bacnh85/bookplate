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
  heartbeatMs = 0,
  idleTimeoutMs = 120 * 1000,
} = {}) {
  const MAX_HEARTBEAT_SEC = 1800;
  const MAX_DRAIN_BACKOFF_MS = 60_000;
  const progressKey = `progress-${bookId}`;
  let putTimer = null;
  let drainTimer = null;
  let deepLinkTimer = null;
  let heartbeatTimer = null;
  let drainRetryAttempt = 0;
  let pendingPos = null;
  let lastPos = null;
  let inFlightFlush = null;
  let inFlightPos = null;
  let suppressProgressSave = false;
  let disposed = false;
  let lastActiveMs = null;
  let sessionMinutesAcc = 0;
  let activeVisible = true;
  let lastActivityMs = null;
  let lastTickMs = null;
  let activeSecAcc = 0;

  function accrueActive(nowMs) {
    if (!activeVisible || lastTickMs === null || lastActivityMs === null) return;
    const cutoff = lastActivityMs + idleTimeoutMs;
    const end = Math.min(nowMs, cutoff);
    if (end > lastTickMs) {
      const deltaMs = Math.min(end - lastTickMs, maxGapMs);
      activeSecAcc += deltaMs / 1000;
    }
    lastTickMs = nowMs;
  }

  function clearHeartbeatTimer() {
    if (heartbeatTimer !== null) {
      clock.clearTimeout(heartbeatTimer);
      heartbeatTimer = null;
    }
  }

  function scheduleHeartbeat() {
    if (disposed || heartbeatMs <= 0 || !activeVisible || heartbeatTimer !== null) return;
    heartbeatTimer = clock.setTimeout(() => {
      heartbeatTimer = null;
      if (disposed || !activeVisible) return;
      const nowMs = clock.now();
      accrueActive(nowMs);
      if (lastPos && activeSecAcc >= 1) {
        if (!pendingPos) {
          pendingPos = {
            cfi: lastPos.cfi,
            pct: lastPos.pct,
            ...(outbox ? { clientTs: new Date(nowMs).toISOString() } : {}),
          };
        }
        flush();
      }
      if (lastActivityMs !== null && nowMs - lastActivityMs < idleTimeoutMs) {
        scheduleHeartbeat();
      }
    }, heartbeatMs);
  }

  function recordActivity() {
    const nowMs = clock.now();
    if (activeVisible) accrueActive(nowMs);
    lastActivityMs = nowMs;
    if (activeVisible && lastTickMs === null) lastTickMs = nowMs;
    if (heartbeatMs > 0 && activeVisible) scheduleHeartbeat();
  }

  function setActive(isVisible) {
    const next = !!isVisible;
    if (next === activeVisible) return;
    const nowMs = clock.now();
    if (!next) {
      accrueActive(nowMs);
      clearHeartbeatTimer();
      activeVisible = false;
      lastTickMs = null;
      if (heartbeatMs > 0 && (pendingPos || (lastPos && activeSecAcc >= 1))) {
        if (!pendingPos && lastPos) {
          pendingPos = {
            cfi: lastPos.cfi,
            pct: lastPos.pct,
            ...(outbox ? { clientTs: new Date(nowMs).toISOString() } : {}),
          };
        }
        flush();
      }
    } else {
      activeVisible = true;
      lastTickMs = nowMs;
      if (heartbeatMs > 0 && lastActivityMs !== null && nowMs - lastActivityMs < idleTimeoutMs) {
        scheduleHeartbeat();
      }
    }
  }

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

  function clearDrainTimer() {
    if (drainTimer !== null) {
      clock.clearTimeout(drainTimer);
      drainTimer = null;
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

  function scheduleDrainRetry() {
    if (disposed || !outbox) return;
    clearDrainTimer();
    const delay = Math.min(MAX_DRAIN_BACKOFF_MS, retryMs * (2 ** drainRetryAttempt));
    drainRetryAttempt += 1;
    drainTimer = clock.setTimeout(() => {
      drainTimer = null;
      if (disposed) return;
      Promise.resolve(outbox.drain?.({ transport }))
        .then((res) => {
          if (disposed) return;
          if (res && res.remaining === 0) {
            clearDrainTimer();
            drainRetryAttempt = 0;
            onStatus?.("");
          } else if (res && res.remaining > 0) {
            scheduleDrainRetry();
          }
        })
        .catch(() => {
          if (!disposed) scheduleDrainRetry();
        });
    }, delay);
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
    const useHeartbeat = heartbeatMs > 0;
    if (useHeartbeat && activeVisible) accrueActive(clock.now());
    const sentSec = useHeartbeat ? Math.min(MAX_HEARTBEAT_SEC, Math.round(activeSecAcc)) : 0;
    const sentMin = useHeartbeat
      ? (outbox ? roundMin(sentSec / 60) : 0)
      : (outbox ? roundMin(sessionMinutesAcc) : 0);
    const payload = useHeartbeat
      ? {
          cfi: pos.cfi,
          pct: pos.pct,
          ...(pos.clientTs ? { client_ts: pos.clientTs } : {}),
          ...(sentSec > 0 ? { duration_sec: sentSec } : {}),
        }
      : outbox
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
        if (useHeartbeat) {
          activeSecAcc = Math.max(0, activeSecAcc - sentSec);
        }
        if (outbox) {
          if (!useHeartbeat) sessionMinutesAcc = Math.max(0, sessionMinutesAcc - sentMin);
          await outbox.clearProgress?.(bookId, {
            sentSessionMinutes: 0,
            sentClientTs: pos.clientTs,
          });
          const remaining = await outbox.list?.();
          if (!remaining || remaining.length === 0) {
            clearDrainTimer();
            drainRetryAttempt = 0;
            onStatus?.("");
          } else if (drainTimer === null) {
            scheduleDrainRetry();
          }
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
          if (useHeartbeat) {
            activeSecAcc = Math.max(0, activeSecAcc - sentSec);
          } else {
            sessionMinutesAcc = Math.max(0, sessionMinutesAcc - sentMin);
          }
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
          scheduleDrainRetry();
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
    lastPos = { cfi, pct };
    if (heartbeatMs > 0) {
      recordActivity();
    } else if (outbox) {
      accumulateSession(nowMs);
    }
    if (outbox) {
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
    clearDrainTimer();
    clearDeepLinkTimer();
    clearHeartbeatTimer();
  }

  return {
    progressKey,
    resolveResume,
    beginDeepLink,
    endDeepLink,
    isSuppressed,
    recordLocation,
    recordActivity,
    setActive,
    flush,
    dispose,
  };
}
