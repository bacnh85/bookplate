/* Shared Client Transport — zero-dependency vanilla ESM.
   Owns JSON requests (CSRF header, same-origin credentials, structured errors),
   chunked SSE stream parsing, and centralized unauthorized callback handling. */

function buildFetchInit(opts = {}) {
  const { headers: rawHeaders, json, noLogout: _noLogout, ...rest } = opts;
  const headers = { ...(rawHeaders || {}), "X-Requested-With": "fetch" };
  const init = { credentials: "same-origin", ...rest, headers };
  if (json !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(json);
  }
  return init;
}

function isAuthExempt(path, noLogout) {
  return Boolean(noLogout) || String(path || "").startsWith("/api/auth");
}

function makeHttpError(status, detail) {
  const err = new Error(detail || `HTTP ${status}`);
  err.status = status;
  err.detail = detail;
  return err;
}

function parseSSELine(line) {
  const trimmed = line.endsWith("\r") ? line.slice(0, -1) : line;
  if (!trimmed.startsWith("data:")) return [];
  const payload = trimmed.slice(5).trim();
  if (!payload) return [];
  let ev;
  try {
    ev = JSON.parse(payload);
  } catch {
    return [];
  }
  if (!ev || typeof ev !== "object") return [];
  const events = [];
  if (ev.error) {
    events.push({ type: "error", error: String(ev.error) });
  }
  if (ev.delta) {
    events.push({ type: "delta", delta: String(ev.delta) });
  }
  if (ev.done) {
    events.push({
      type: "done",
      reply: ev.reply,
      actions: Array.isArray(ev.actions) ? ev.actions : [],
      data: ev,
    });
  }
  return events;
}

function makeAbortError(signal) {
  if (signal?.reason && typeof signal.reason === "object" && signal.reason.name) return signal.reason;
  const err = new Error("The operation was aborted.");
  err.name = "AbortError";
  return err;
}

function buildResponseError(status, statusText, data) {
  const detail = data?.detail ?? (statusText || "");
  const message = typeof detail === "string" ? detail : (statusText || `HTTP ${status}`);
  const err = makeHttpError(status, message);
  err.detail = detail;
  return err;
}

export function createClientTransport({ fetchImpl, onUnauthorized } = {}) {
  const doFetch = fetchImpl || ((...args) => globalThis.fetch(...args));

  function checkUnauthorized(response, path, noLogout) {
    if (response.status === 401 && !isAuthExempt(path, noLogout)) {
      onUnauthorized?.();
      throw makeHttpError(401, "signed out");
    }
  }

  async function request(path, opts = {}) {
    const r = await doFetch(path, buildFetchInit(opts));
    checkUnauthorized(r, path, opts.noLogout);
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      throw buildResponseError(r.status, r.statusText, data);
    }
    return data;
  }

  async function fetchRaw(path, opts = {}) {
    const r = await doFetch(path, buildFetchInit(opts));
    checkUnauthorized(r, path, opts.noLogout);
    return r;
  }

  async function* streamSSE(path, opts = {}) {
    const { signal } = opts;
    if (signal?.aborted) throw makeAbortError(signal);
    const r = await doFetch(path, buildFetchInit(opts));
    checkUnauthorized(r, path, opts.noLogout);
    if (!r.ok) {
      const data = await r.json().catch(() => ({}));
      throw buildResponseError(r.status, r.statusText, data);
    }
    const ctype = (r.headers.get("content-type") || "").toLowerCase();
    if (!ctype.includes("text/event-stream") || !r.body) {
      const data = await r.json().catch(() => ({}));
      if (signal?.aborted) throw makeAbortError(signal);
      yield {
        type: "done",
        reply: data?.reply,
        actions: Array.isArray(data?.actions) ? data.actions : [],
        data,
      };
      return;
    }

    const reader = r.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    let finished = false;
    async function* yieldLines(lines) {
      for (const line of lines) {
        for (const ev of parseSSELine(line)) {
          if (signal?.aborted) throw makeAbortError(signal);
          yield ev;
        }
      }
    }
    try {
      while (true) {
        if (signal?.aborted) throw makeAbortError(signal);
        const { done, value } = await reader.read();
        if (signal?.aborted) throw makeAbortError(signal);
        if (done) {
          finished = true;
          buf += decoder.decode();
          yield* yieldLines(buf.split("\n"));
          break;
        }
        buf += decoder.decode(value, { stream: true });
        const lines = buf.split("\n");
        buf = lines.pop() || "";
        yield* yieldLines(lines);
      }
    } finally {
      if (!finished) {
        try { await reader.cancel(); } catch { /* ignore cancel error */ }
      }
      try { reader.releaseLock?.(); } catch { /* ignore */ }
    }
  }

  return { request, fetchRaw, streamSSE };
}
