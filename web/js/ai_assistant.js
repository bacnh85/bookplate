/* Headless AI Assistant & Action Card controller — zero-dependency vanilla ESM.
   Consumes streamed replies strictly through injected Client Transport, owns
   bounded conversation history persistence, abort & generation guards,
   Action Card state transitions across all 6 card types, and session reset. */

export const AI_HISTORY_STORAGE_KEY = "ai-history";
export const AI_HISTORY_LIMIT = 20;
export const AI_SEND_LIMIT = 16;

const KNOWN_ACTION_TYPES = new Set([
  "queue",
  "collection_create",
  "collection_add",
  "remetadata",
  "refetch_cover",
  "update_meta",
]);

function loadHistory(storage) {
  try {
    const raw = storage?.get?.(AI_HISTORY_STORAGE_KEY);
    const saved = JSON.parse(raw || "[]");
    if (!Array.isArray(saved)) return [];
    return saved
      .filter((m) => m && (m.role === "user" || m.role === "assistant") && typeof m.content === "string")
      .slice(-AI_HISTORY_LIMIT);
  } catch {
    return [];
  }
}

export function createAiAssistant({
  transport,
  downloadQueue,
  storage = null,
  onCollectionsChanged = null,
  onShelfChanged = null,
} = {}) {
  if (!transport || typeof transport.request !== "function" || typeof transport.streamSSE !== "function") {
    throw new TypeError("createAiAssistant requires a transport with request() and streamSSE()");
  }
  if (!downloadQueue || typeof downloadQueue.enqueue !== "function") {
    throw new TypeError("createAiAssistant requires a downloadQueue with enqueue()");
  }

  let nextId = 1;
  const uid = (prefix) => `${prefix}-${nextId++}`;

  let history = loadHistory(storage);
  let messages = history.map((m) => ({
    id: uid("msg"),
    role: m.role,
    content: m.content,
    streaming: false,
    stopped: false,
    actions: [],
  }));
  let pending = false;
  let typing = false;
  let error = "";
  let activeCtrl = null;
  let streamGen = 0;
  let sessionGen = 0;
  const actionMap = new Map();
  const listeners = new Set();

  function createActionCard(a) {
    if (!a || !KNOWN_ACTION_TYPES.has(a.type)) return null;
    const id = uid("act");
    let label = "";
    let subtitle = "";
    let applyLabel = "Apply";
    let meta = null;
    if (a.type === "queue") {
      label = String(a.name || a.id || "");
      subtitle = [a.authors, String(a.extension || "").toUpperCase(), a.size].filter(Boolean).join(" · ");
      applyLabel = "Add to queue";
    } else if (a.type === "collection_create" || a.type === "collection_add") {
      const bookIds = Array.isArray(a.book_ids) ? [...a.book_ids] : [];
      const n = bookIds.length;
      label = a.type === "collection_create"
        ? `Create collection "${a.name}"${n ? ` with ${n} book${n === 1 ? "" : "s"}` : ""}`
        : `Add ${n} book${n === 1 ? "" : "s"} to collection #${a.collection_id}`;
      meta = {
        cid: a.collection_id,
        created: false,
        reused: false,
        failed: bookIds,
        total: n,
      };
    } else if (a.type === "remetadata") {
      label = `Re-fetch metadata for #${a.book_id}${a.query ? ` — hint: "${a.query}"` : ""}`;
    } else if (a.type === "refetch_cover") {
      label = `Re-fetch cover for #${a.book_id}`;
      applyLabel = "Re-fetch";
    } else if (a.type === "update_meta") {
      label = "Correct book fields";
    }
    const card = {
      id,
      type: a.type,
      action: a,
      label,
      subtitle,
      applyLabel,
      status: "idle",
      resolved: false,
      dismissed: false,
      busy: false,
      detail: "",
      reused: false,
      diff: null,
      metaResult: null,
    };
    const entry = { card, raw: a, meta };
    actionMap.set(id, entry);
    if (a.type === "update_meta") {
      const sGen = sessionGen;
      const fields = Object.entries(a.fields || {});
      transport.request(`/api/books/${encodeURIComponent(a.book_id)}`).then((b) => {
        if (sGen !== sessionGen || actionMap.get(id) !== entry || card.resolved || card.dismissed) return;
        card.diff = fields.map(([field, after]) => ({
          field,
          before: b?.[field] ?? "—",
          after,
          hasBefore: true,
        }));
        notify();
      }).catch(() => {
        if (sGen !== sessionGen || actionMap.get(id) !== entry || card.resolved || card.dismissed) return;
        card.diff = fields.map(([field, after]) => ({
          field,
          before: null,
          after,
          hasBefore: false,
        }));
        notify();
      });
    }
    return card;
  }

  async function applyAction(cardId) {
    const entry = actionMap.get(cardId);
    if (!entry) return;
    const { card, raw: a, meta } = entry;
    if (card.busy || card.resolved || card.dismissed) return;
    const sGen = sessionGen;
    const isStale = () => sGen !== sessionGen || actionMap.get(cardId) !== entry;
    card.busy = true;
    error = "";
    notify();

    try {
      if (a.type === "queue") {
        const j = await downloadQueue.enqueue(a);
        if (isStale()) return;
        if (j?.status === "failed") {
          card.status = "warn";
          card.detail = j.error || "The queue rejected this item";
        } else {
          card.status = "done";
          card.detail = "Queued ✓ — see Downloads";
        }
        card.resolved = true;
      } else if (a.type === "collection_create" || a.type === "collection_add") {
        if (a.type === "collection_create" && !meta.created) {
          try {
            const res = await transport.request("/api/collections", { method: "POST", json: { name: a.name } });
            if (isStale()) return;
            meta.cid = res.id;
          } catch (e) {
            if (isStale()) return;
            if (e?.status !== 409 && !/already exists/i.test(e?.message || "")) throw e;
            const cols = await transport.request("/api/collections");
            if (isStale()) return;
            const target = String(a.name || "").toLowerCase();
            const found = (Array.isArray(cols) ? cols : []).find((c) => String(c?.name || "").toLowerCase() === target);
            if (!found) throw e;
            meta.cid = found.id;
            meta.reused = true;
          }
          meta.created = true;
        }
        const still = [];
        for (const bid of meta.failed) {
          try {
            await transport.request(`/api/collections/${meta.cid}/books`, {
              method: "POST",
              json: { book_id: bid },
            });
          } catch {
            still.push(bid);
          }
          if (isStale()) return;
        }
        meta.failed = still;
        onCollectionsChanged?.();
        card.reused = meta.reused;
        if (meta.failed.length === 0) {
          card.status = "done";
          card.detail = meta.reused ? "Added to existing ✓" : "Done ✓";
          card.resolved = true;
        } else {
          card.status = "warn";
          card.applyLabel = "Retry missing";
          card.detail = `${meta.failed.length} of ${meta.total} couldn't be added — not on your shelf?`;
          card.resolved = false;
        }
      } else if (a.type === "remetadata") {
        const out = await transport.request(`/api/books/${encodeURIComponent(a.book_id)}/remetadata`, {
          method: "POST",
          json: { query: a.query || "" },
        });
        if (isStale()) return;
        const beforeTitle = out?.before?.title;
        const afterTitle = out?.after?.title;
        const changedCount = Array.isArray(out?.changed) ? out.changed.length : 0;
        card.metaResult = { beforeTitle, afterTitle, changedCount };
        card.detail = beforeTitle !== afterTitle
          ? `${beforeTitle} → ${afterTitle}`
          : `refreshed ✓${changedCount ? ` (${changedCount} fields)` : ""}`;
        card.status = "done";
        card.resolved = true;
        onShelfChanged?.();
      } else if (a.type === "refetch_cover") {
        const out = await transport.request(`/api/books/${encodeURIComponent(a.book_id)}/cover`, {
          method: "POST",
          json: {},
        });
        if (isStale()) return;
        card.detail = out?.updated ? "Cover updated ✓" : "No better cover found";
        card.status = "done";
        card.resolved = true;
        onShelfChanged?.();
      } else if (a.type === "update_meta") {
        await transport.request(`/api/books/${encodeURIComponent(a.book_id)}`, {
          method: "PATCH",
          json: a.fields || {},
        });
        if (isStale()) return;
        card.detail = "Fields updated ✓";
        card.status = "done";
        card.resolved = true;
        onShelfChanged?.();
      }
    } catch (e) {
      if (isStale()) return;
      card.status = "error";
      card.detail = e?.message || String(e);
      error = card.detail;
    } finally {
      if (!isStale()) {
        card.busy = false;
        notify();
      }
    }
  }

  function dismissAction(cardId) {
    const entry = actionMap.get(cardId);
    if (!entry || entry.card.dismissed) return;
    entry.card.dismissed = true;
    notify();
  }

  function saveHistory() {
    try {
      storage?.set?.(AI_HISTORY_STORAGE_KEY, JSON.stringify(history.slice(-AI_HISTORY_LIMIT)));
    } catch { /* ignore storage failure */ }
  }

  function getSnapshot() {
    return {
      messages: messages.map((m) => ({
        ...m,
        actions: m.actions.map((c) => ({ ...c, diff: c.diff ? c.diff.map((d) => ({ ...d })) : null })),
      })),
      history: history.map((m) => ({ ...m })),
      pending,
      typing,
      error,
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

  async function send(rawText) {
    const text = String(rawText ?? "").trim();
    if (pending || !text) return;
    const gen = ++streamGen;
    error = "";
    const userMsg = { id: uid("msg"), role: "user", content: text, streaming: false, stopped: false, actions: [] };
    messages.push(userMsg);
    history.push({ role: "user", content: text });
    history = history.slice(-AI_HISTORY_LIMIT);
    saveHistory();
    pending = true;
    typing = true;
    const ctrl = new AbortController();
    activeCtrl = ctrl;
    notify();

    let finalDone = null;
    let assistantMsg = null;
    let accText = "";
    try {
      const stream = transport.streamSSE("/api/ai/chat/stream", {
        method: "POST",
        json: { messages: history.slice(-AI_SEND_LIMIT) },
        signal: ctrl.signal,
      });
      for await (const ev of stream) {
        if (gen !== streamGen) return;
        if (ev.type === "error") {
          throw new Error(ev.error || "AI error");
        }
        if (ev.type === "delta" && ev.delta) {
          typing = false;
          if (!assistantMsg) {
            assistantMsg = {
              id: uid("msg"),
              role: "assistant",
              content: "",
              streaming: true,
              stopped: false,
              actions: [],
            };
            messages.push(assistantMsg);
          }
          accText += ev.delta;
          assistantMsg.content = accText;
          notify();
        }
        if (ev.type === "done") finalDone = ev;
      }
      if (gen !== streamGen) return;
      const reply = finalDone?.reply || accText || "(empty reply)";
      const rawActions = Array.isArray(finalDone?.actions) ? finalDone.actions : [];
      const cards = rawActions.map(createActionCard).filter(Boolean);
      history.push({ role: "assistant", content: reply });
      history = history.slice(-AI_HISTORY_LIMIT);
      saveHistory();
      if (assistantMsg) {
        assistantMsg.content = reply;
        assistantMsg.streaming = false;
        assistantMsg.actions = cards;
      } else {
        messages.push({ id: uid("msg"), role: "assistant", content: reply, streaming: false, stopped: false, actions: cards });
      }
    } catch (e) {
      if (gen !== streamGen) return;
      if (e?.name === "AbortError") {
        if (assistantMsg && accText) {
          const stoppedReply = `${accText} (stopped)`;
          assistantMsg.content = stoppedReply;
          assistantMsg.streaming = false;
          assistantMsg.stopped = true;
          history.push({ role: "assistant", content: stoppedReply });
          history = history.slice(-AI_HISTORY_LIMIT);
          saveHistory();
        } else if (assistantMsg) {
          messages = messages.filter((m) => m !== assistantMsg);
        }
      } else {
        if (assistantMsg) {
          messages = messages.filter((m) => m !== assistantMsg);
        }
        error = e?.message || String(e);
      }
    } finally {
      if (gen === streamGen) {
        activeCtrl = null;
        pending = false;
        typing = false;
        notify();
      }
    }
  }

  function stop() {
    activeCtrl?.abort();
  }

  function resetStateInternal({ removeStorage = false } = {}) {
    sessionGen++;
    streamGen++;
    const ctrl = activeCtrl;
    activeCtrl = null;
    ctrl?.abort();
    pending = false;
    typing = false;
    error = "";
    messages = [];
    history = [];
    actionMap.clear();
    if (removeStorage) {
      try {
        storage?.remove?.(AI_HISTORY_STORAGE_KEY);
      } catch { /* ignore storage failure */ }
    } else {
      saveHistory();
    }
    notify();
  }

  function clear() {
    resetStateInternal({ removeStorage: false });
  }

  function resetSession() {
    resetStateInternal({ removeStorage: true });
  }

  return {
    send,
    stop,
    clear,
    resetSession,
    applyAction,
    dismissAction,
    getSnapshot,
    subscribe,
  };
}
