/* Headless Download Queue — zero-dependency vanilla ESM.
   Owns unified enqueue across arbitrary Book Sources, single instant-fail retry,
   polling lifecycle, quota refresh coordination, retry/remove actions, and session reset. */

export const QUEUE_TERMINAL = ["done", "failed", "canceled"];
export const POLL_INTERVAL_MS = 3000;

function normalizeQueueSource(raw) {
  const s = String(raw ?? "").trim();
  const lower = s.toLowerCase();
  if (!lower || lower === "zlib" || lower === "zlibrary") return "zlibrary";
  return s;
}

function buildEnqueuePayload(item = {}) {
  return {
    id: item.id,
    name: item.name,
    authors: item.authors,
    cover: item.cover,
    extension: item.extension,
    size: item.size,
    isbn: item.isbn || "",
    year: item.year || "",
    language: item.language || "",
    publisher: item.publisher || "",
    description: item.description || "",
  };
}

export function formatQuota(l) {
  if (!l || typeof l !== "object") return "";
  if (l.total_allowed != null) {
    const count = Array.isArray(l.accounts) ? l.accounts.length : 0;
    return `Daily quota: ${l.total_remaining ?? "?"} of ${l.total_allowed ?? "?"} downloads left across ${count} account${count === 1 ? "" : "s"}`;
  }
  return `Daily quota: ${l.daily_remaining ?? "?"} of ${l.daily_allowed ?? "?"} downloads left`;
}

function applyRetryResponse(job, res) {
  if (res && typeof res === "object" && res.status) {
    return { ...job, ...res };
  }
  if (res?.ok === true) {
    return { ...job, status: "queued", error: "" };
  }
  if (res?.ok === false) {
    return { ...job, error: res.error || job.error || "Retry failed" };
  }
  return job;
}

export function createDownloadQueue({
  transport,
  scheduler = {
    setInterval: (...args) => globalThis.setInterval(...args),
    clearInterval: (id) => globalThis.clearInterval(id),
  },
  pollIntervalMs = POLL_INTERVAL_MS,
  canFetchQuota = () => true,
  formatQuota: formatQuotaFn = formatQuota,
} = {}) {
  if (!transport || typeof transport.request !== "function") {
    throw new TypeError("createDownloadQueue requires a transport with request()");
  }

  let jobs = [];
  let queueMap = new Map();
  let prevStatuses = new Map();
  let dialogOpen = false;
  let quota = null;
  let quotaText = "";
  let quotaLoading = false;
  let timer = null;
  let sessionGen = 0;
  const listeners = new Set();

  function isActive(job) {
    return !QUEUE_TERMINAL.includes(job?.status);
  }

  function rebuildMap() {
    queueMap = new Map(
      jobs
        .filter((j) => j && j.zlib_id != null)
        .map((j) => [String(j.zlib_id), j]),
    );
  }

  function getSnapshot() {
    return {
      jobs: jobs.slice(),
      activeCount: jobs.filter(isActive).length,
      dialogOpen,
      polling: timer !== null,
      quota,
      quotaText,
      quotaLoading,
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

  function getJob(zlibId) {
    if (zlibId == null) return null;
    return queueMap.get(String(zlibId)) || null;
  }

  function syncPolling() {
    const need = dialogOpen || jobs.some(isActive);
    if (need && timer === null) {
      timer = scheduler.setInterval(() => { refresh(); }, pollIntervalMs);
    } else if (!need && timer !== null) {
      scheduler.clearInterval(timer);
      timer = null;
    }
  }

  function upsertJob(job, fallbackId) {
    if (!job || typeof job !== "object") return;
    const key = job.zlib_id != null ? String(job.zlib_id) : (fallbackId != null ? String(fallbackId) : null);
    const normalized = key && job.zlib_id == null ? { ...job, zlib_id: key } : job;
    const idx = jobs.findIndex((x) => (x.id != null && normalized.id != null && x.id === normalized.id)
      || (key && String(x.zlib_id) === key));
    if (idx >= 0) {
      jobs = jobs.map((x, i) => (i === idx ? normalized : x));
    } else {
      jobs = [normalized, ...jobs];
    }
    rebuildMap();
    if (normalized.id != null && normalized.status) {
      prevStatuses.set(normalized.id, normalized.status);
    }
  }

  async function refreshQuota() {
    const gen = sessionGen;
    if (!canFetchQuota()) {
      if (quota !== null || quotaText !== "" || quotaLoading) {
        quota = null;
        quotaText = "";
        quotaLoading = false;
        notify();
      }
      return "";
    }
    quotaLoading = true;
    notify();
    try {
      const l = await transport.request("/api/zlib/limits");
      if (gen !== sessionGen) return quotaText;
      quota = l ?? null;
      quotaText = formatQuotaFn(l);
      quotaLoading = false;
      notify();
    } catch {
      if (gen !== sessionGen) return quotaText;
      quota = null;
      quotaText = "";
      quotaLoading = false;
      notify();
    }
    return quotaText;
  }

  async function refresh() {
    const gen = sessionGen;
    let finishedNow = false;
    try {
      const data = await transport.request("/api/zlib/queue");
      if (gen !== sessionGen) return jobs.slice();
      jobs = Array.isArray(data?.jobs) ? data.jobs : [];
      finishedNow = jobs.some((j) => {
        const prev = prevStatuses.get(j.id);
        return prev && prev !== j.status && (j.status === "done" || j.status === "failed");
      });
      prevStatuses = new Map(jobs.map((j) => [j.id, j.status]));
      rebuildMap();
    } catch {
      if (gen !== sessionGen) return jobs.slice();
    }
    syncPolling();
    notify();
    if (finishedNow) refreshQuota();
    return jobs.slice();
  }

  function setDialogOpen(open) {
    const next = Boolean(open);
    const wasOpen = dialogOpen;
    dialogOpen = next;
    syncPolling();
    if (next && !wasOpen) {
      notify();
      refresh();
      refreshQuota();
    } else if (!next && wasOpen) {
      notify();
    }
  }

  async function enqueue(item) {
    const gen = sessionGen;
    const source = normalizeQueueSource(item?.source);
    const queueUrl = `/api/sources/${encodeURIComponent(source)}/queue`;
    let job = await transport.request(queueUrl, {
      method: "POST",
      json: buildEnqueuePayload(item),
    });
    if (job?.status === "failed") {
      if (gen === sessionGen) {
        upsertJob(job, item?.id);
        notify();
      }
      const retried = await transport.request(`/api/zlib/queue/${encodeURIComponent(job.id)}/retry`, {
        method: "POST",
      });
      job = applyRetryResponse(job, retried);
    }
    if (gen === sessionGen) {
      upsertJob(job, item?.id);
      syncPolling();
      notify();
      refresh();
    }
    return job;
  }

  async function retryJob(id) {
    const gen = sessionGen;
    const res = await transport.request(`/api/zlib/queue/${encodeURIComponent(id)}/retry`, {
      method: "POST",
    });
    if (gen !== sessionGen) return;
    const existing = jobs.find((j) => String(j.id) === String(id));
    if (existing) {
      const next = applyRetryResponse(existing, res);
      upsertJob(next);
      syncPolling();
      notify();
    }
    await refresh();
  }

  async function removeJob(id) {
    const gen = sessionGen;
    await transport.request(`/api/zlib/queue/${encodeURIComponent(id)}`, {
      method: "DELETE",
    });
    if (gen !== sessionGen) return;
    jobs = jobs.filter((j) => String(j.id) !== String(id));
    prevStatuses.delete(id);
    rebuildMap();
    syncPolling();
    notify();
    await refresh();
  }

  function resetSession() {
    sessionGen++;
    if (timer !== null) {
      scheduler.clearInterval(timer);
      timer = null;
    }
    jobs = [];
    queueMap = new Map();
    prevStatuses = new Map();
    dialogOpen = false;
    quota = null;
    quotaText = "";
    quotaLoading = false;
    notify();
  }

  return {
    enqueue,
    refresh,
    refreshQuota,
    retryJob,
    removeJob,
    setDialogOpen,
    getJob,
    getSnapshot,
    subscribe,
    resetSession,
  };
}
