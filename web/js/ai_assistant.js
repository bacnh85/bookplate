/* Headless AI Assistant & Action Card controller — zero-dependency vanilla ESM.
   Consumes streamed replies strictly through injected Client Transport, owns
   bounded conversation history persistence (including Action Cards), abort &
   generation guards, live tool-status progress, error retry, Action Card state
   transitions across all 9 card types, batch applyAll(), and session reset. */

export const AI_HISTORY_STORAGE_KEY = "ai-history";
export const AI_HISTORY_LIMIT = 20;
export const AI_SEND_LIMIT = 16;

const KNOWN_ACTION_TYPES = new Set([
  "queue",
  "collection_create",
  "collection_add",
  "collection_remove",
  "wishlist_add",
  "journal_update",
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
      .slice(-AI_HISTORY_LIMIT)
      .map((m) => {
        if (m.role === "assistant" && Array.isArray(m.actions) && m.actions.length) {
          return { role: m.role, content: m.content, actions: m.actions };
        }
        return { role: m.role, content: m.content };
      });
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
  onWishlistChanged = null,
} = {}) {
  if (!transport || typeof transport.request !== "function" || typeof transport.streamSSE !== "function") {
    throw new TypeError("createAiAssistant requires a transport with request() and streamSSE()");
  }
  if (!downloadQueue || typeof downloadQueue.enqueue !== "function") {
    throw new TypeError("createAiAssistant requires a downloadQueue with enqueue()");
  }

  let nextId = 1;
  const uid = (prefix) => `${prefix}-${nextId++}`;

  const actionMap = new Map();

  function createActionCard(a, persisted = null) {
    if (!a || !KNOWN_ACTION_TYPES.has(a.type)) return null;
    const id = uid("act");
    let label = "";
    let subtitle = "";
    let applyLabel = "Apply";
    let meta = null;
    let source = "";
    let inLibrary = false;
    let bookId = null;

    if (a.type === "queue") {
      label = String(a.name || a.id || "");
      subtitle = [a.authors, String(a.extension || "").toUpperCase(), a.size].filter(Boolean).join(" · ");
      applyLabel = "Add to queue";
      source = String(a.source || "");
      inLibrary = Boolean(a.in_library);
      bookId = a.book_id ?? null;
    } else if (a.type === "collection_create" || a.type === "collection_add" || a.type === "collection_remove") {
      const bookIds = Array.isArray(a.book_ids) ? [...a.book_ids] : [];
      const n = bookIds.length;
      if (a.type === "collection_create") {
        label = `Create collection "${a.name}"${n ? ` with ${n} book${n === 1 ? "" : "s"}` : ""}`;
      } else if (a.type === "collection_add") {
        label = `Add ${n} book${n === 1 ? "" : "s"} to collection #${a.collection_id}`;
      } else {
        label = `Remove ${n} book${n === 1 ? "" : "s"} from collection #${a.collection_id}`;
        applyLabel = "Remove";
      }
      meta = persisted?.meta
        ? { ...persisted.meta, failed: Array.isArray(persisted.meta.failed) ? [...persisted.meta.failed] : bookIds }
        : {
            cid: a.collection_id,
            created: false,
            reused: false,
            failed: bookIds,
            total: n,
          };
    } else if (a.type === "wishlist_add") {
      label = `Add "${a.title}" to Wishlist`;
      const seriesPart = a.series ? `${a.series}${a.series_index != null ? ` #${a.series_index}` : ""}` : "";
      subtitle = [a.authors, seriesPart, a.notes].filter(Boolean).join(" · ");
      applyLabel = "Add to Wishlist";
    } else if (a.type === "journal_update") {
      label = `Update journal for #${a.book_id}`;
      const parts = [];
      if (a.status) parts.push(`status: ${a.status}`);
      if (a.rating != null) parts.push(`rating: ${a.rating}★`);
      if (a.tags) parts.push(`tags: ${a.tags}`);
      if (a.review) parts.push("review");
      subtitle = parts.join(" · ");
      applyLabel = "Update journal";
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
      source,
      inLibrary,
      bookId,
      label,
      subtitle,
      applyLabel: persisted?.applyLabel || applyLabel,
      status: persisted?.status || "idle",
      resolved: Boolean(persisted?.resolved),
      dismissed: Boolean(persisted?.dismissed),
      busy: false,
      detail: persisted?.detail || "",
      reused: Boolean(persisted?.reused),
      diff: null,
      metaResult: persisted?.metaResult || null,
    };
    const entry = { card, raw: a, meta };
    actionMap.set(id, entry);
    if (a.type === "update_meta" && !card.resolved && !card.dismissed) {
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

  function serializeCard(card) {
    const entry = actionMap.get(card.id);
    const out = {
      action: card.action,
      status: card.status,
      resolved: card.resolved,
      dismissed: card.dismissed,
      detail: card.detail,
      reused: card.reused,
      applyLabel: card.applyLabel,
    };
    if (card.metaResult) out.metaResult = card.metaResult;
    if (entry?.meta) out.meta = entry.meta;
    return out;
  }

  let history = loadHistory(storage);
  let pending = false;
  let typing = false;
  let toolStatus = "";
  let error = "";
  let lastFailedPrompt = "";
  let activeCtrl = null;
  let streamGen = 0;
  let sessionGen = 0;
  const listeners = new Set();

  let messages = history.map((m) => {
    const cards = m.role === "assistant" && Array.isArray(m.actions)
      ? m.actions.map((saved) => createActionCard(saved?.action || saved, saved?.action ? saved : null)).filter(Boolean)
      : [];
    return {
      id: uid("msg"),
      role: m.role,
      content: m.content,
      streaming: false,
      stopped: false,
      actions: cards,
    };
  });

  function persistMessagesHistory() {
    const next = [];
    for (const m of messages) {
      if (m.streaming) continue;
      if (m.role === "user") {
        next.push({ role: "user", content: m.content });
      } else if (m.role === "assistant") {
        const entry = { role: "assistant", content: m.content };
        if (m.actions.length) entry.actions = m.actions.map(serializeCard);
        next.push(entry);
      }
    }
    history = next.slice(-AI_HISTORY_LIMIT);
    saveHistory();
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
      } else if (a.type === "wishlist_add") {
        const payload = { title: a.title, source: "ai" };
        for (const k of ["authors", "isbn", "series", "series_index", "cover_url", "notes"]) {
          if (a[k] != null && a[k] !== "") payload[k] = a[k];
        }
        await transport.request("/api/wishlist", { method: "POST", json: payload });
        if (isStale()) return;
        card.status = "done";
        card.detail = "Added to Wishlist ✓";
        card.resolved = true;
        onWishlistChanged?.();
      } else if (a.type === "journal_update") {
        const payload = {};
        for (const k of ["status", "rating", "tags", "review"]) {
          if (a[k] != null && a[k] !== "") payload[k] = a[k];
        }
        await transport.request(`/api/books/${encodeURIComponent(a.book_id)}/meta`, {
          method: "PUT",
          json: payload,
        });
        if (isStale()) return;
        card.status = "done";
        card.detail = "Journal updated ✓";
        card.resolved = true;
        onShelfChanged?.();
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
      } else if (a.type === "collection_remove") {
        const still = [];
        for (const bid of meta.failed) {
          try {
            await transport.request(
              `/api/collections/${encodeURIComponent(meta.cid)}/books/${encodeURIComponent(bid)}`,
              { method: "DELETE" },
            );
          } catch {
            still.push(bid);
          }
          if (isStale()) return;
        }
        meta.failed = still;
        onCollectionsChanged?.();
        if (meta.failed.length === 0) {
          card.status = "done";
          card.detail = "Removed ✓";
          card.resolved = true;
        } else {
          card.status = "warn";
          card.applyLabel = "Retry missing";
          card.detail = `${meta.failed.length} of ${meta.total} couldn't be removed`;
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
        persistMessagesHistory();
        notify();
      }
    }
  }

  async function applyAll(msgId) {
    const msg = messages.find((m) => m.id === msgId);
    if (!msg) return;
    const sGen = sessionGen;
    const targets = msg.actions.filter((c) => !c.resolved && !c.dismissed && !c.busy).map((c) => c.id);
    for (const cid of targets) {
      if (sGen !== sessionGen) return;
      await applyAction(cid);
    }
  }

  function dismissAction(cardId) {
    const entry = actionMap.get(cardId);
    if (!entry || entry.card.dismissed) return;
    entry.card.dismissed = true;
    persistMessagesHistory();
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
      toolStatus,
      error,
      canRetry: Boolean(error && lastFailedPrompt && !pending),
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

  async function runStream(text, { appendUser }) {
    const gen = ++streamGen;
    error = "";
    toolStatus = "";
    if (appendUser) {
      const userMsg = { id: uid("msg"), role: "user", content: text, streaming: false, stopped: false, actions: [] };
      messages.push(userMsg);
      history.push({ role: "user", content: text });
      history = history.slice(-AI_HISTORY_LIMIT);
      saveHistory();
    }
    pending = true;
    typing = true;
    const ctrl = new AbortController();
    activeCtrl = ctrl;
    notify();

    let finalDone = null;
    let assistantMsg = null;
    let accText = "";
    try {
      const outbound = history
        .slice(-AI_SEND_LIMIT)
        .map((m) => ({ role: m.role, content: m.content }));
      const stream = transport.streamSSE("/api/ai/chat/stream", {
        method: "POST",
        json: { messages: outbound },
        signal: ctrl.signal,
      });
      for await (const ev of stream) {
        if (gen !== streamGen) return;
        if (ev.type === "error") {
          throw new Error(ev.error || "AI error");
        }
        if (ev.type === "tool") {
          toolStatus = String(ev.status || "Running tool…");
          typing = true;
          notify();
          continue;
        }
        if (ev.type === "delta" && ev.delta) {
          typing = false;
          toolStatus = "";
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
      const cards = rawActions.map((a) => createActionCard(a)).filter(Boolean);
      const histEntry = { role: "assistant", content: reply };
      if (cards.length) histEntry.actions = cards.map(serializeCard);
      history.push(histEntry);
      history = history.slice(-AI_HISTORY_LIMIT);
      saveHistory();
      lastFailedPrompt = "";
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
        lastFailedPrompt = "";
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
        lastFailedPrompt = text;
      }
    } finally {
      if (gen === streamGen) {
        activeCtrl = null;
        pending = false;
        typing = false;
        toolStatus = "";
        notify();
      }
    }
  }

  async function send(rawText) {
    const text = String(rawText ?? "").trim();
    if (pending || !text) return;
    await runStream(text, { appendUser: true });
  }

  async function retry() {
    if (pending || !lastFailedPrompt) return;
    await runStream(lastFailedPrompt, { appendUser: false });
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
    toolStatus = "";
    error = "";
    lastFailedPrompt = "";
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
    retry,
    stop,
    clear,
    resetSession,
    applyAction,
    applyAll,
    dismissAction,
    getSnapshot,
    subscribe,
  };
}
