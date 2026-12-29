/* Bookplate Unified Notebook, Vocabulary & Hybrid Daily Review Hub. */
import { renderQuoteCard } from "./quote_card.js";

export function initNotebook({ api, esc, toast, openReader, showView, confirmDialog }) {
  const $ = (s) => document.querySelector(s);

  let activeTab = "highlights";
  let hlSearchTimer = null;
  let vocabSearchTimer = null;
  let activeTag = "";
  let vocabTag = "";
  let hlOffset = 0;
  const HL_LIMIT = 50;
  let vocabOffset = 0;
  const VOCAB_LIMIT = 50;
  let shelfBooksCache = [];
  let reviewData = null;
  let reviewIdx = 0;
  let vocabRevealed = false;
  let reviewFilter = "all";  // "all" | "highlights" | "vocab"
  let linkTarget = null;
  let editingVocabId = null;
  let hlReqSeq = 0;
  let vocabReqSeq = 0;
  let reviewReqSeq = 0;
  let submittingReview = false;
  let pendingBookFilter = "";
  let lastReviewUndo = null; // { logId, type, item, requeued }

  function setBadge(el, count) {
    if (!el) return;
    const n = Number(count) || 0;
    el.hidden = n <= 0;
    el.textContent = n > 99 ? "99+" : String(n);
  }

  function updateAllBadges(counts) {
    const total = (counts?.due_highlights || 0) + (counts?.due_vocab || 0);
    setBadge($("#notebook-due-badge"), total);
    setBadge($("#nb-tab-review-badge"), total);
  }

  async function refreshDueBadge() {
    try {
      const data = await api("/api/review/today");
      updateAllBadges(data.counts);
      return data;
    } catch {
      return null;
    }
  }

  async function loadHomeReview() {
    const card = $("#home-review");
    if (!card) return;
    try {
      const data = await api("/api/review/today");
      const c = data.counts || {};
      updateAllBadges(c);
      const total = (c.due_highlights || 0) + (c.due_vocab || 0);
      if (total <= 0) {
        card.hidden = true;
        return;
      }
      const bits = [];
      if (c.due_highlights > 0) bits.push(`${c.due_highlights} highlight${c.due_highlights === 1 ? "" : "s"}`);
      if (c.due_vocab > 0) bits.push(`${c.due_vocab} vocab card${c.due_vocab === 1 ? "" : "s"}`);
      if (c.streak_days > 0) bits.push(`${c.streak_days}-day streak`);
      $("#home-review-sub").textContent = `${bits.join(" · ")} ready to review today`;
      card.hidden = false;
    } catch {
      card.hidden = true;
    }
  }

  function setTab(tab, skipLoad = false) {
    const allowed = ["highlights", "club", "vocab", "review"];
    const nextTab = allowed.includes(tab) ? tab : "highlights";
    const changed = nextTab !== activeTab;
    activeTab = nextTab;
    if (changed) {
      activeTag = "";
      if ($("#nb-hl-source")) $("#nb-hl-source").value = activeTab === "club" ? "shared" : "all";
      if ($("#nb-hl-member")) $("#nb-hl-member").value = "";
    }
    document.querySelectorAll(".nb-tab").forEach((b) => {
      const on = b.dataset.nbTab === activeTab;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    const isHl = activeTab === "highlights" || activeTab === "club";
    const isClub = activeTab === "club";
    if ($("#nb-pane-highlights")) $("#nb-pane-highlights").hidden = !isHl;
    if ($("#nb-pane-vocab")) $("#nb-pane-vocab").hidden = activeTab !== "vocab";
    if ($("#nb-pane-review")) $("#nb-pane-review").hidden = activeTab !== "review";
    if ($("#nb-hl-toolbar-filters")) $("#nb-hl-toolbar-filters").hidden = false;
    if ($("#nb-hl-member")) $("#nb-hl-member").hidden = !isClub;
    if ($("#nb-hl-fav-wrap")) $("#nb-hl-fav-wrap").hidden = isClub;
    if ($("#nb-hl-review-state")) $("#nb-hl-review-state").hidden = isClub;
    if ($("#nb-tag-chips")) $("#nb-tag-chips").hidden = !$("#nb-tag-chips").children.length;
    if ($("#nb-ext-banner")) $("#nb-ext-banner").hidden = isClub || !$("#nb-ext-banner").dataset.hasExt;
    if (!skipLoad) {
      if (isHl) {
        hlOffset = 0;
        loadTags();
        loadHighlights();
      } else if (activeTab === "vocab") {
        vocabOffset = 0;
        loadTags();
        loadVocab();
      } else if (activeTab === "review") {
        loadDailyReview();
      }
    }
  }

  async function loadNotebook(tab = null) {
    if (tab) setTab(tab, true);
    else setTab(activeTab, true);
    if (activeTab === "highlights" || activeTab === "club") {
      await Promise.all([loadTags(), loadHighlights(), refreshDueBadge()]);
    } else if (activeTab === "vocab") {
      await Promise.all([loadTags(), loadVocab(), refreshDueBadge()]);
    } else {
      await loadDailyReview();
    }
  }

  async function loadTags() {
    const box = $("#nb-tag-chips");
    const vbox = $("#nb-vocab-tag-chips");
    try {
      const tagQs = activeTab === "club" ? "?source=shared" : "";
      const tags = await api(`/api/notebook/tags${tagQs}`);
      const renderInto = (el, cur, onPick) => {
        if (!el) return;
        if (!tags.length) { el.innerHTML = ""; el.hidden = true; return; }
        el.hidden = false;
        el.innerHTML = `<button type="button" class="chip ${!cur ? "active" : ""}" data-nb-tag="">All tags</button>`
          + tags.slice(0, 24).map((t) =>
            `<button type="button" class="chip ${cur.toLowerCase() === t.tag.toLowerCase() ? "active" : ""}" data-nb-tag="${esc(t.tag)}">#${esc(t.tag)} <span class="chip-count">${t.count}</span></button>`
          ).join("");
        el.querySelectorAll("[data-nb-tag]").forEach((btn) => {
          btn.onclick = () => onPick(btn.dataset.nbTag || "");
        });
      };
      renderInto(box, activeTag, (val) => { activeTag = val; hlOffset = 0; loadTags(); loadHighlights(); });
      renderInto(vbox, vocabTag, (val) => { vocabTag = val; vocabOffset = 0; loadTags(); loadVocab(); });
    } catch {
      if (box) box.hidden = true;
      if (vbox) vbox.hidden = true;
    }
  }

  function highlightFilterParams() {
    const p = new URLSearchParams();
    const q = ($("#nb-hl-search")?.value || "").trim();
    if (q) p.set("q", q);
    const src = pendingBookFilter || $("#nb-hl-source")?.value || (activeTab === "club" ? "shared" : "all");
    if (activeTab === "club") {
      p.set("source", "shared");
      if (src.startsWith("book:")) p.set("book_id", src.slice(5));
      const member = $("#nb-hl-member")?.value || "";
      if (member) p.set("member", member);
    } else {
      if (src.startsWith("book:")) {
        p.set("source", "shelf");
        p.set("book_id", src.slice(5));
      } else {
        p.set("source", src);
      }
      if ($("#nb-hl-fav")?.checked) p.set("favorited", "1");
      const rs = $("#nb-hl-review-state")?.value || "";
      if (rs) p.set("review_state", rs);
    }
    if (activeTag) p.set("tag", activeTag);
    const color = $("#nb-hl-color")?.value || "";
    if (color) p.set("color", color);
    const kind = $("#nb-hl-kind")?.value || "";
    if (kind) p.set("kind", kind);
    return p;
  }

  async function loadHighlights() {
    const list = $("#nb-hl-list");
    const empty = $("#nb-hl-empty");
    const countEl = $("#nb-hl-count");
    if (!list) return;
    const seq = ++hlReqSeq;
    const reqTab = activeTab;
    const p = highlightFilterParams();
    p.set("limit", String(HL_LIMIT));
    p.set("offset", String(hlOffset));
    try {
      const data = await api(`/api/notebook/highlights?${p.toString()}`);
      if (seq !== hlReqSeq || activeTab !== reqTab) return;
      const items = data.items || [];
      const total = data.total || 0;
      if (countEl) countEl.textContent = `${total} ${total === 1 ? "item" : "items"}`;

      // Populate book dropdown preserving selection
      const sel = $("#nb-hl-source");
      if (sel) {
        const cur = pendingBookFilter || sel.value || (activeTab === "club" ? "shared" : "all");
        pendingBookFilter = "";
        const bookOpts = (data.books || []).map((b) =>
          `<option value="book:${b.id}">${esc(b.title)} (${b.count})</option>`
        ).join("");
        if (activeTab === "club") {
          sel.innerHTML = `<option value="shared">All shared books</option>`
            + (bookOpts ? `<optgroup label="Books">${bookOpts}</optgroup>` : "");
          sel.value = [...sel.options].some((o) => o.value === cur) ? cur : "shared";
        } else {
          sel.innerHTML = `<option value="all">All sources</option>`
            + `<option value="shelf">On shelf</option>`
            + `<option value="external">External (unlinked)</option>`
            + (bookOpts ? `<optgroup label="Books">${bookOpts}</optgroup>` : "");
          sel.value = [...sel.options].some((o) => o.value === cur) ? cur : "all";
        }
      }

      // Populate Book Club member filter preserving selection
      const msel = $("#nb-hl-member");
      if (msel && activeTab === "club") {
        const curM = msel.value || "";
        const mOpts = (data.members || []).map((m) =>
          `<option value="${esc(m.username)}">${esc(m.username)} (${m.count})</option>`
        ).join("");
        msel.innerHTML = `<option value="">All members</option>${mOpts}`;
        msel.value = [...msel.options].some((o) => o.value === curM) ? curM : "";
      }

      // External unlinked groups banner
      const extBanner = $("#nb-ext-banner");
      const extGroups = data.external_groups || [];
      if (extBanner) {
        extBanner.dataset.hasExt = extGroups.length ? "1" : "";
        if (activeTab === "club" || !extGroups.length) {
          extBanner.hidden = true;
          extBanner.innerHTML = "";
        } else {
          extBanner.hidden = false;
          extBanner.innerHTML = `<div class="nb-ext-head"><strong>Unlinked external books</strong><span class="result-sub">Link imported Kindle/Kobo highlights to a shelf book to jump straight to it.</span></div>`
            + `<div class="nb-ext-chips">${extGroups.slice(0, 8).map((g, idx) =>
              `<button type="button" class="btn-ghost nb-ext-chip" data-ext-idx="${idx}">${esc(g.source_title)}${g.source_authors ? ` — ${esc(g.source_authors)}` : ""} (${g.count}) · Link</button>`
            ).join("")}</div>`;
          extBanner.querySelectorAll("[data-ext-idx]").forEach((btn) => {
            btn.onclick = () => openLinkDialog(extGroups[Number(btn.dataset.extIdx)]);
          });
        }
      }

      if (!items.length) {
        list.innerHTML = "";
        if (empty) {
          empty.hidden = false;
          empty.textContent = activeTab === "club"
            ? "No Book Club highlights yet. Opt in to sharing an annotation in the reader to share it with household members who have the same book."
            : "No matching highlights yet. Highlight passages in the reader or import from Kindle / Kobo.";
        }
        renderPager("#nb-hl-pager", total, hlOffset, HL_LIMIT, (off) => { hlOffset = off; loadHighlights(); });
        return;
      }
      if (empty) empty.hidden = true;
      list.innerHTML = "";
      for (const it of items) {
        list.append(renderHighlightCard(it));
      }
      renderPager("#nb-hl-pager", total, hlOffset, HL_LIMIT, (off) => { hlOffset = off; loadHighlights(); });
    } catch (err) {
      if (seq !== hlReqSeq) return;
      list.innerHTML = `<div class="error-line">${esc(err.message)}</div>`;
    }
  }

  function renderHighlightCard(it) {
    const card = document.createElement("article");
    card.className = `nb-card nb-hl-card nb-color-${esc(it.color || "yellow")}`;
    const srcBadge = it.is_external
      ? `<span class="badge">${esc((it.source_kind || "external").toUpperCase())}</span>`
      : (it.source_kind && it.source_kind !== "bookplate" ? `<span class="badge">${esc(it.source_kind.toUpperCase())}</span>` : "");
    const authorBadge = !it.is_own && it.username ? `<span class="badge nb-club-badge">${esc(it.username)}</span>` : "";
    const favLabel = it.favorited ? "★" : "☆";
    const locText = it.source_location ? ` · ${esc(it.source_location)}` : "";

    const header = document.createElement("div");
    header.className = "nb-card-head";
    header.innerHTML = `<div class="nb-card-source">
        <span class="nb-card-title">${esc(it.display_title)}</span>
        ${it.display_authors ? `<span class="nb-card-author">${esc(it.display_authors)}</span>` : ""}
        ${srcBadge}${authorBadge}
        <span class="result-sub">${esc(it.kind === "bookmark" ? "Bookmark" : "")}${locText}</span>
      </div>`;

    const body = document.createElement("div");
    body.className = "nb-card-body";
    if (it.kind === "bookmark" && !it.text) {
      body.innerHTML = `<div class="nb-bookmark-loc">🔖 Bookmark ${esc(it.cfi || it.source_location || "")}</div>`;
    } else if (it.text) {
      const bq = document.createElement("blockquote");
      bq.className = "nb-quote";
      bq.textContent = it.text;
      body.append(bq);
    }

    const noteEl = document.createElement("div");
    noteEl.className = "nb-note";
    if (it.note) noteEl.textContent = it.note;
    else noteEl.hidden = true;
    body.append(noteEl);

    const tagsEl = document.createElement("div");
    tagsEl.className = "nb-tags";
    for (const t of it.tags_list || []) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "nb-tag-chip";
      chip.textContent = `#${t}`;
      chip.onclick = () => {
        activeTag = t;
        hlOffset = 0;
        loadTags();
        loadHighlights();
      };
      tagsEl.append(chip);
    }
    if ((it.tags_list || []).length) body.append(tagsEl);

    const actions = document.createElement("div");
    actions.className = "nb-card-actions";
    if (!it.is_external && it.book_id) {
      const jump = document.createElement("button");
      jump.type = "button";
      jump.className = "btn-ghost";
      jump.textContent = it.cfi ? "Jump to passage" : "Open book";
      jump.onclick = () => openReader(it.book_id, it.cfi || "");
      actions.append(jump);
    } else if (it.is_own && it.is_external) {
      const linkBtn = document.createElement("button");
      linkBtn.type = "button";
      linkBtn.className = "btn-ghost";
      linkBtn.textContent = "Link to book";
      linkBtn.onclick = () => openLinkDialog({
        source_title: it.source_title,
        source_authors: it.source_authors,
        annotation_ids: [it.id],
      });
      actions.append(linkBtn);
    }

    if (it.text) {
      const qbtn = document.createElement("button");
      qbtn.type = "button";
      qbtn.className = "btn-ghost";
      qbtn.textContent = "Quote card";
      qbtn.onclick = () => downloadQuoteCard(it.text, it.display_title, it.display_authors);
      actions.append(qbtn);
    }

    if (it.is_own) {
      const favBtn = document.createElement("button");
      favBtn.type = "button";
      favBtn.className = `btn-ghost nb-fav-btn ${it.favorited ? "active" : ""}`;
      favBtn.textContent = favLabel;
      favBtn.title = it.favorited ? "Unfavorite" : "Favorite";
      favBtn.onclick = async () => {
        try {
          const out = await api(`/api/annotations/${it.id}`, { method: "PATCH", json: { favorited: !it.favorited } });
          it.favorited = !!out.favorited;
          favBtn.textContent = it.favorited ? "★" : "☆";
          favBtn.classList.toggle("active", it.favorited);
        } catch (err) { toast(err.message, "error"); }
      };
      actions.append(favBtn);

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn-ghost";
      editBtn.textContent = "Edit";
      editBtn.onclick = () => openInlineEdit(card, it, () => { loadTags(); loadHighlights(); });
      actions.append(editBtn);

      if (it.review_state === "archived") {
        const unarchBtn = document.createElement("button");
        unarchBtn.type = "button";
        unarchBtn.className = "btn-ghost nb-unarchive-btn";
        unarchBtn.textContent = "Unarchive";
        unarchBtn.onclick = async () => {
          try {
            await api(`/api/annotations/${it.id}`, { method: "PATCH", json: { review_state: "active" } });
            toast("Highlight restored", "ok");
            loadHighlights();
            refreshDueBadge();
          } catch (err) { toast(err.message, "error"); }
        };
        actions.append(unarchBtn);
      }

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn-ghost nb-del-btn";
      delBtn.textContent = "Delete";
      delBtn.onclick = async () => {
        if (!(await confirmDialog("Delete this highlight?", "", "Delete"))) return;
        try {
          await api(`/api/annotations/${it.id}`, { method: "DELETE" });
          toast("Highlight deleted", "ok");
          const remaining = ($("#nb-hl-list")?.children.length || 1) - 1;
          if (remaining <= 0 && hlOffset > 0) hlOffset = Math.max(0, hlOffset - HL_LIMIT);
          loadTags();
          loadHighlights();
          refreshDueBadge();
        } catch (err) { toast(err.message, "error"); }
      };
      actions.append(delBtn);
    }

    card.append(header, body, actions);
    return card;
  }

  function openInlineEdit(card, it, onSaved) {
    let box = card.querySelector(".nb-inline-edit");
    if (box) { box.remove(); return; }
    box = document.createElement("div");
    box.className = "nb-inline-edit";
    box.innerHTML = `
      <textarea rows="3" placeholder="Add a note…">${esc(it.note || "")}</textarea>
      <input type="text" placeholder="Tags (comma-separated)" value="${esc(it.tags || "")}">
      <div class="nb-inline-btns">
        <button type="button" class="btn-ghost nb-edit-cancel">Cancel</button>
        <button type="button" class="btn-primary nb-edit-save">Save</button>
      </div>`;
    const ta = box.querySelector("textarea");
    const ti = box.querySelector("input");
    box.querySelector(".nb-edit-cancel").onclick = () => box.remove();
    box.querySelector(".nb-edit-save").onclick = async () => {
      try {
        const updated = await api(`/api/annotations/${it.id}`, {
          method: "PATCH",
          json: { note: ta.value.trim(), tags: ti.value.trim() },
        });
        it.note = updated.note || "";
        it.tags = updated.tags || "";
        it.tags_list = it.tags ? it.tags.split(",").map((s) => s.trim()).filter(Boolean) : [];
        toast("Saved", "ok");
        onSaved();
      } catch (err) { toast(err.message, "error"); }
    };
    card.append(box);
    ta.focus();
  }

  function downloadQuoteCard(text, title, author) {
    const canvas = renderQuoteCard(text, title, author);
    canvas.toBlob((blob) => {
      if (!blob) return;
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "bookplate-quote.png";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    }, "image/png");
  }

  /* ---------- Vocabulary ---------- */
  async function loadVocab() {
    const list = $("#nb-vocab-list");
    const empty = $("#nb-vocab-empty");
    const countEl = $("#nb-vocab-count");
    if (!list) return;
    const seq = ++vocabReqSeq;
    const p = new URLSearchParams();
    const q = ($("#nb-vocab-search")?.value || "").trim();
    const st = $("#nb-vocab-state")?.value || "";
    const bid = $("#nb-vocab-book")?.value || "";
    if (q) p.set("q", q);
    if (st) p.set("state", st);
    if (bid) p.set("book_id", bid);
    if (vocabTag) p.set("tag", vocabTag);
    p.set("limit", String(VOCAB_LIMIT));
    p.set("offset", String(vocabOffset));
    try {
      const data = await api(`/api/vocab?${p.toString()}`);
      if (seq !== vocabReqSeq) return;
      const items = data.items || [];
      const total = data.total || 0;
      if (countEl) countEl.textContent = `${total} ${total === 1 ? "word" : "words"}`;

      const bsel = $("#nb-vocab-book");
      if (bsel && Array.isArray(data.books)) {
        const curB = bsel.value || "";
        const opts = data.books.map((b) =>
          `<option value="${b.id}">${esc(b.title)} (${b.count})</option>`
        ).join("");
        bsel.innerHTML = `<option value="">All books</option>${opts}`;
        bsel.value = [...bsel.options].some((o) => o.value === curB) ? curB : "";
      }

      const extBanner = $("#nb-vocab-ext-banner");
      const extGroups = data.external_groups || [];
      if (extBanner) {
        if (!extGroups.length) {
          extBanner.hidden = true;
          extBanner.innerHTML = "";
        } else {
          extBanner.hidden = false;
          extBanner.innerHTML = `<div class="nb-ext-head"><strong>Unlinked external vocabulary</strong><span class="result-sub">Link imported Kobo WordList entries to a shelf book.</span></div>`
            + `<div class="nb-ext-chips">${extGroups.slice(0, 8).map((g, idx) =>
              `<button type="button" class="btn-ghost nb-ext-chip" data-vext-idx="${idx}">${esc(g.source_title)}${g.source_authors ? ` — ${esc(g.source_authors)}` : ""} (${g.count}) · Link</button>`
            ).join("")}</div>`;
          extBanner.querySelectorAll("[data-vext-idx]").forEach((btn) => {
            btn.onclick = () => openLinkDialog(extGroups[Number(btn.dataset.vextIdx)]);
          });
        }
      }
      if (!items.length) {
        list.innerHTML = "";
        if (empty) empty.hidden = false;
        renderPager("#nb-vocab-pager", total, vocabOffset, VOCAB_LIMIT, (off) => { vocabOffset = off; loadVocab(); });
        return;
      }
      if (empty) empty.hidden = true;
      list.innerHTML = "";
      for (const v of items) list.append(renderVocabCard(v));
      renderPager("#nb-vocab-pager", total, vocabOffset, VOCAB_LIMIT, (off) => { vocabOffset = off; loadVocab(); });
    } catch (err) {
      if (seq !== vocabReqSeq) return;
      list.innerHTML = `<div class="error-line">${esc(err.message)}</div>`;
    }
  }

  function renderVocabCard(v) {
    const card = document.createElement("article");
    card.className = "nb-card nb-vocab-card";
    const metaBits = [v.state];
    if (v.interval_days > 0) metaBits.push(`interval ${Math.round(v.interval_days)}d`);
    if (v.display_title) metaBits.push(v.display_title);
    card.innerHTML = `
      <div class="nb-card-head">
        <div class="nb-vocab-word">${esc(v.word)}</div>
        <span class="badge">${esc(v.state || "new")}</span>
      </div>
      ${v.definition ? `<div class="nb-vocab-def">${esc(v.definition)}</div>` : ""}
      ${v.translation ? `<div class="nb-vocab-trans">${v.target_lang ? `<span class="result-sub">${esc(v.target_lang)}:</span> ` : ""}${esc(v.translation)}</div>` : ""}
      ${v.context_sentence ? `<div class="nb-vocab-ctx">“${esc(v.context_sentence)}”</div>` : ""}
      ${v.notes ? `<div class="nb-note">${esc(v.notes)}</div>` : ""}
      ${(v.tags_list || []).length ? `<div class="nb-tags">${v.tags_list.map((t) => `<span class="nb-tag-chip">#${esc(t)}</span>`).join("")}</div>` : ""}
      <div class="nb-vocab-meta result-sub">${esc(metaBits.join(" · "))}</div>`;

    const actions = document.createElement("div");
    actions.className = "nb-card-actions";
    if (!v.is_external && v.book_id) {
      const jump = document.createElement("button");
      jump.type = "button"; jump.className = "btn-ghost";
      jump.textContent = v.cfi ? "Jump to passage" : "Open book";
      jump.onclick = () => openReader(v.book_id, v.cfi || "");
      actions.append(jump);
    }
    const edit = document.createElement("button");
    edit.type = "button"; edit.className = "btn-ghost"; edit.textContent = "Edit";
    edit.onclick = () => openVocabDialog(v);
    actions.append(edit);
    const sus = document.createElement("button");
    sus.type = "button"; sus.className = "btn-ghost";
    sus.textContent = v.state === "suspended" ? "Unsuspend" : "Suspend";
    sus.onclick = async () => {
      try {
        const nextState = v.state === "suspended"
          ? ((v.repetitions || 0) > 0 ? "review" : "new")
          : "suspended";
        await api(`/api/vocab/${v.id}`, { method: "PATCH", json: { state: nextState } });
        loadVocab();
        refreshDueBadge();
      } catch (err) { toast(err.message, "error"); }
    };
    actions.append(sus);
    const del = document.createElement("button");
    del.type = "button"; del.className = "btn-ghost nb-del-btn"; del.textContent = "Delete";
    del.onclick = async () => {
      if (!(await confirmDialog(`Delete "${v.word}"?`, "", "Delete"))) return;
      try {
        await api(`/api/vocab/${v.id}`, { method: "DELETE" });
        toast("Word deleted", "ok");
        const remaining = ($("#nb-vocab-list")?.children.length || 1) - 1;
        if (remaining <= 0 && vocabOffset > 0) vocabOffset = Math.max(0, vocabOffset - VOCAB_LIMIT);
        loadVocab();
        loadTags();
        refreshDueBadge();
      } catch (err) { toast(err.message, "error"); }
    };
    actions.append(del);
    card.append(actions);
    return card;
  }

  function openVocabDialog(item = null) {
    editingVocabId = item ? item.id : null;
    $("#nb-vocab-dlg-title").textContent = item ? "Edit word" : "Add vocabulary word";
    $("#nb-v-word").value = item?.word || "";
    $("#nb-v-def").value = item?.definition || "";
    $("#nb-v-trans").value = item?.translation || "";
    $("#nb-v-lang").value = item?.target_lang || "";
    $("#nb-v-ctx").value = item?.context_sentence || "";
    $("#nb-v-notes").value = item?.notes || "";
    $("#nb-v-tags").value = item?.tags || "";
    $("#nb-v-error").textContent = "";
    $("#nb-vocab-dialog").showModal();
  }

  $("#nb-vocab-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      word: $("#nb-v-word").value.trim(),
      definition: $("#nb-v-def").value.trim(),
      translation: $("#nb-v-trans").value.trim(),
      target_lang: $("#nb-v-lang").value.trim(),
      context_sentence: $("#nb-v-ctx").value.trim(),
      notes: $("#nb-v-notes").value.trim(),
      tags: $("#nb-v-tags").value.trim(),
    };
    $("#nb-v-error").textContent = "";
    try {
      if (editingVocabId) {
        await api(`/api/vocab/${editingVocabId}`, { method: "PATCH", json: payload });
        toast("Word updated", "ok");
      } else {
        const res = await api("/api/vocab", { method: "POST", json: payload });
        toast(res.merged ? "Merged into existing card" : "Word saved", "ok");
      }
      $("#nb-vocab-dialog").close();
      loadVocab();
      loadTags();
      refreshDueBadge();
    } catch (err) {
      $("#nb-v-error").textContent = err.message;
    }
  });

  /* ---------- Daily Review (Hybrid SM-2 + Resurfacing) ---------- */
  function buildReviewQueue() {
    if (!reviewData) return [];
    const hs = (reviewData.highlights || []).map((item) => ({ type: "highlight", item }));
    const vs = (reviewData.vocab || []).map((item) => ({ type: "vocab", item }));
    if (reviewFilter === "highlights") return hs;
    if (reviewFilter === "vocab") return vs;
    return [...vs, ...hs];
  }

  async function loadDailyReview() {
    const stage = $("#nb-review-stage");
    if (!stage) return;
    const seq = ++reviewReqSeq;
    try {
      const data = await api("/api/review/today");
      if (seq !== reviewReqSeq) return;
      reviewData = data;
      reviewIdx = 0;
      vocabRevealed = false;
      updateAllBadges(reviewData.counts);
      const s = reviewData.settings || {};
      if ($("#nb-rs-highlights")) $("#nb-rs-highlights").value = String(s.daily_highlights ?? 5);
      if ($("#nb-rs-vocab")) $("#nb-rs-vocab").value = String(s.daily_vocab ?? 10);
      if ($("#nb-rs-external")) $("#nb-rs-external").checked = s.include_external !== false;
      renderReviewCard();
    } catch (err) {
      if (seq !== reviewReqSeq) return;
      stage.innerHTML = `<div class="error-line">${esc(err.message)}</div>`;
    }
  }

  function renderReviewCard() {
    const stage = $("#nb-review-stage");
    const stats = $("#nb-review-stats");
    if (!stage || !reviewData) return;
    const c = reviewData.counts || {};
    const queue = buildReviewQueue();
    if (stats) {
      stats.textContent = `Today: ${c.reviewed_highlights || 0}/${c.daily_highlights || 0} highlights · ${c.reviewed_vocab || 0}/${c.daily_vocab || 0} vocab · ${c.streak_days || 0}-day streak`;
    }
    if (!queue.length || reviewIdx >= queue.length) {
      stage.innerHTML = `<div class="nb-review-done">
        <h3>All caught up for today</h3>
        <p class="result-sub">${c.streak_days ? `Current streak: ${c.streak_days} day${c.streak_days === 1 ? "" : "s"}.` : "Come back tomorrow for your next session."}</p>
      </div>`;
      return;
    }

    const entry = queue[reviewIdx];
    const progress = `<div class="nb-review-prog result-sub">Card ${reviewIdx + 1} of ${queue.length} · ${entry.type === "vocab" ? "Vocabulary flashcard" : "Highlight resurfacing"}</div>`;

    if (entry.type === "highlight") {
      const it = entry.item;
      stage.innerHTML = `${progress}
        <article class="nb-review-card nb-color-${esc(it.color || "yellow")}">
          <div class="nb-review-src"><strong>${esc(it.display_title)}</strong>${it.display_authors ? ` · ${esc(it.display_authors)}` : ""}</div>
          <blockquote class="nb-review-quote">${esc(it.text || "")}</blockquote>
          ${it.note ? `<div class="nb-note">${esc(it.note)}</div>` : ""}
          ${(it.tags_list || []).length ? `<div class="nb-tags">${it.tags_list.map((t) => `<span class="nb-tag-chip">#${esc(t)}</span>`).join("")}</div>` : ""}
          <div class="nb-review-btns">
            <button type="button" class="btn-ghost" data-rv="archive">Archive</button>
            <button type="button" class="btn-ghost" data-rv="snooze">Snooze 7d</button>
            <button type="button" class="btn-ghost" data-rv="favorite">${it.favorited ? "★ Favorited" : "★ Favorite"}</button>
            <button type="button" class="btn-primary" data-rv="keep">Keep</button>
          </div>
          <div class="nb-review-extra">
            ${!it.is_external && it.book_id ? `<button type="button" class="btn-ghost" id="nb-rv-jump">Jump to book</button>` : ""}
            <button type="button" class="btn-ghost" id="nb-rv-edit">Edit note / tags</button>
          </div>
        </article>`;
      stage.querySelector("#nb-rv-jump")?.addEventListener("click", () => openReader(it.book_id, it.cfi || ""));
      stage.querySelector("#nb-rv-edit")?.addEventListener("click", () =>
        openInlineEdit(stage.querySelector(".nb-review-card"), it, () => renderReviewCard())
      );
      stage.querySelectorAll("[data-rv]").forEach((btn) => {
        btn.onclick = () => submitReview("highlight", it.id, btn.dataset.rv);
      });
    } else {
      const v = entry.item;
      const ni = v.next_intervals || {};
      const fmtInt = (d, fallback) => (d ? `${d}d` : fallback);
      stage.innerHTML = `${progress}
        <article class="nb-review-card nb-review-vocab">
          <div class="nb-review-src">${v.display_title ? `${esc(v.display_title)}` : "Vocabulary"} · <span class="badge">${esc(v.state)}</span></div>
          <div class="nb-rv-word">${esc(v.word)}</div>
          ${v.context_sentence ? `<div class="nb-vocab-ctx">“${esc(v.context_sentence)}”</div>` : ""}
          ${vocabRevealed
            ? `<div class="nb-rv-answer">
                ${v.definition ? `<div class="nb-vocab-def">${esc(v.definition)}</div>` : ""}
                ${v.translation ? `<div class="nb-vocab-trans">${v.target_lang ? `<span class="result-sub">${esc(v.target_lang)}:</span> ` : ""}${esc(v.translation)}</div>` : ""}
                ${v.notes ? `<div class="nb-note">${esc(v.notes)}</div>` : ""}
              </div>
              <div class="nb-review-btns nb-sm2-btns">
                <button type="button" class="btn-danger" data-rv="again" title="Shortcut: 1">Again <span class="rv-int">(&lt;1d)</span></button>
                <button type="button" class="btn-ghost" data-rv="hard" title="Shortcut: 2">Hard <span class="rv-int">(${esc(fmtInt(ni.hard, "1d"))})</span></button>
                <button type="button" class="btn-primary" data-rv="good" title="Shortcut: 3">Good <span class="rv-int">(${esc(fmtInt(ni.good, "1d"))})</span></button>
                <button type="button" class="btn-ghost" data-rv="easy" title="Shortcut: 4">Easy <span class="rv-int">(${esc(fmtInt(ni.easy, "4d"))})</span></button>
              </div>`
            : `<div class="nb-review-btns"><button type="button" class="btn-primary" id="nb-rv-reveal" title="Shortcut: Space">Show answer</button></div>`
          }
          ${!v.is_external && v.book_id ? `<div class="nb-review-extra"><button type="button" class="btn-ghost" id="nb-rv-jump">Jump to passage</button></div>` : ""}
        </article>`;
      stage.querySelector("#nb-rv-reveal")?.addEventListener("click", () => { vocabRevealed = true; renderReviewCard(); });
      stage.querySelector("#nb-rv-jump")?.addEventListener("click", () => openReader(v.book_id, v.cfi || ""));
      stage.querySelectorAll("[data-rv]").forEach((btn) => {
        btn.onclick = () => submitReview("vocab", v.id, btn.dataset.rv);
      });
    }
  }

  function updateUndoBtn() {
    const btn = $("#nb-rv-undo");
    if (btn) btn.hidden = !lastReviewUndo;
  }

  async function submitReview(itemType, itemId, action) {
    if (submittingReview) return;
    submittingReview = true;
    const btns = document.querySelectorAll("#nb-review-stage [data-rv]");
    btns.forEach((b) => { b.disabled = true; });
    try {
      const res = await api("/api/review/submit", {
        method: "POST",
        json: { item_type: itemType, item_id: itemId, action },
      });
      const requeued = itemType === "vocab" && action === "again";
      if (reviewData) {
        reviewData.counts = res.counts;
        if (itemType === "highlight") {
          reviewData.highlights = reviewData.highlights.filter((x) => x.id !== itemId);
        } else if (requeued && res.item) {
          reviewData.vocab = reviewData.vocab.filter((x) => x.id !== itemId);
          reviewData.vocab.push(res.item);
        } else {
          reviewData.vocab = reviewData.vocab.filter((x) => x.id !== itemId);
        }
      }
      if (res.review_log_id) {
        lastReviewUndo = { logId: res.review_log_id, type: itemType, itemId, requeued };
      }
      updateUndoBtn();
      updateAllBadges(res.counts);
      vocabRevealed = false;
      renderReviewCard();
    } catch (err) {
      toast(err.message, "error");
      btns.forEach((b) => { b.disabled = false; });
    } finally {
      submittingReview = false;
    }
  }

  async function undoLastReview() {
    if (!lastReviewUndo || submittingReview) return;
    submittingReview = true;
    const undo = lastReviewUndo;
    try {
      const res = await api("/api/review/undo", {
        method: "POST",
        json: { log_id: undo.logId },
      });
      lastReviewUndo = null;
      updateUndoBtn();
      if (reviewData) {
        reviewData.counts = res.counts;
        if (res.item) {
          if (res.item_type === "highlight") {
            reviewData.highlights = [res.item, ...reviewData.highlights.filter((x) => x.id !== res.item_id)];
          } else {
            reviewData.vocab = [res.item, ...reviewData.vocab.filter((x) => x.id !== res.item_id)];
          }
        }
      }
      updateAllBadges(res.counts);
      reviewIdx = 0;
      vocabRevealed = false;
      renderReviewCard();
      toast("Review undone", "ok");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      submittingReview = false;
    }
  }

  $("#nb-rv-undo")?.addEventListener("click", () => { undoLastReview(); });

  document.addEventListener("keydown", (e) => {
    const view = $("#notebook-view");
    if (!view || view.hidden || activeTab !== "review") return;
    if (document.querySelector("dialog[open]")) return;
    const tag = (document.activeElement?.tagName || "").toUpperCase();
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || document.activeElement?.isContentEditable) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.code === "Space") {
      const revBtn = $("#nb-rv-reveal");
      if (revBtn) {
        e.preventDefault();
        revBtn.click();
      }
      return;
    }
    const idx = ["1", "2", "3", "4"].indexOf(e.key);
    if (idx >= 0) {
      const btns = document.querySelectorAll("#nb-review-stage [data-rv]");
      if (btns[idx] && !btns[idx].disabled) {
        e.preventDefault();
        btns[idx].click();
      }
    }
  });

  $("#nb-rs-save")?.addEventListener("click", async () => {
    try {
      await api("/api/review/settings", {
        method: "PUT",
        json: {
          daily_highlights: Math.max(0, Math.min(50, parseInt($("#nb-rs-highlights").value, 10) || 0)),
          daily_vocab: Math.max(0, Math.min(100, parseInt($("#nb-rs-vocab").value, 10) || 0)),
          include_external: !!$("#nb-rs-external").checked,
        },
      });
      toast("Review settings saved", "ok");
      loadDailyReview();
    } catch (err) { toast(err.message, "error"); }
  });

  /* ---------- Link external highlights dialog ---------- */
  async function openLinkDialog(group) {
    linkTarget = group;
    $("#nb-link-desc").textContent = `Link "${group.source_title}"${group.source_authors ? ` by ${group.source_authors}` : ""} to a book on your shelf:`;
    $("#nb-link-error").textContent = "";
    const sel = $("#nb-link-book");
    sel.innerHTML = `<option value="">Loading books…</option>`;
    $("#nb-link-dialog").showModal();
    try {
      shelfBooksCache = await api("/api/books");
      sel.innerHTML = `<option value="">Select a book…</option>`
        + shelfBooksCache.map((b) => `<option value="${b.id}">${esc(b.title)}${b.authors ? ` — ${esc(b.authors)}` : ""}</option>`).join("");
    } catch (err) {
      $("#nb-link-error").textContent = err.message;
    }
  }

  $("#nb-link-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const bookId = parseInt($("#nb-link-book").value, 10);
    if (!bookId || !linkTarget) { $("#nb-link-error").textContent = "Select a book first."; return; }
    try {
      const payload = { book_id: bookId };
      if (linkTarget.annotation_ids?.length) payload.annotation_ids = linkTarget.annotation_ids;
      else {
        payload.source_title = linkTarget.source_title || "";
        payload.source_authors = linkTarget.source_authors || "";
      }
      const res = await api("/api/notebook/link", { method: "POST", json: payload });
      toast(`Linked ${res.linked} highlight${res.linked === 1 ? "" : "s"}${res.vocab_linked ? ` + ${res.vocab_linked} word${res.vocab_linked === 1 ? "" : "s"}` : ""}`, "ok");
      $("#nb-link-dialog").close();
      if (activeTab === "vocab") loadVocab();
      else loadHighlights();
    } catch (err) {
      $("#nb-link-error").textContent = err.message;
    }
  });

  /* ---------- Kindle / Kobo Importer with Preview ---------- */
  let pendingImportFile = null;
  function resetImportModal() {
    pendingImportFile = null;
    if ($("#nb-imp-file")) $("#nb-imp-file").value = "";
    if ($("#nb-imp-preview")) { $("#nb-imp-preview").hidden = true; $("#nb-imp-preview").innerHTML = ""; }
    if ($("#nb-imp-confirm")) $("#nb-imp-confirm").hidden = true;
    if ($("#nb-imp-error")) $("#nb-imp-error").textContent = "";
    if ($("#nb-imp-wishlist")) $("#nb-imp-wishlist").checked = false;
  }

  $("#nb-import-btn")?.addEventListener("click", () => {
    resetImportModal();
    $("#nb-import-dialog").showModal();
  });

  $("#nb-imp-source")?.addEventListener("change", (e) => {
    const fi = $("#nb-imp-file");
    pendingImportFile = null;
    if (fi) {
      fi.value = "";
      fi.accept = e.target.value === "kobo" ? ".sqlite,.db" : ".txt";
    }
    if ($("#nb-imp-preview")) { $("#nb-imp-preview").hidden = true; $("#nb-imp-preview").innerHTML = ""; }
    if ($("#nb-imp-confirm")) $("#nb-imp-confirm").hidden = true;
    if ($("#nb-imp-error")) $("#nb-imp-error").textContent = "";
  });

  $("#nb-imp-file")?.addEventListener("change", () => {
    pendingImportFile = null;
    if ($("#nb-imp-preview")) { $("#nb-imp-preview").hidden = true; $("#nb-imp-preview").innerHTML = ""; }
    if ($("#nb-imp-confirm")) $("#nb-imp-confirm").hidden = true;
    if ($("#nb-imp-error")) $("#nb-imp-error").textContent = "";
  });

  async function runImport(dryRun) {
    const src = $("#nb-imp-source").value === "kobo" ? "kobo" : "kindle";
    const file = dryRun ? $("#nb-imp-file").files?.[0] : pendingImportFile;
    if (!file) { $("#nb-imp-error").textContent = "Choose a file first."; return; }
    $("#nb-imp-error").textContent = "";
    const fd = new FormData();
    fd.append("file", file);
    fd.append("dry_run", dryRun ? "true" : "false");
    fd.append("add_unmatched_to_wishlist", $("#nb-imp-wishlist").checked ? "true" : "false");
    const btn = dryRun ? $("#nb-imp-preview-btn") : $("#nb-imp-confirm");
    btn.disabled = true;
    try {
      const res = await api(`/api/notebook/import/${src}`, { method: "POST", body: fd });
      if (dryRun) {
        pendingImportFile = file;
        const box = $("#nb-imp-preview");
        box.hidden = false;
        box.innerHTML = `
          <div class="nb-imp-stats">
            <div><strong>${res.new_highlights}</strong> new highlight${res.new_highlights === 1 ? "" : "s"} (${res.duplicate_highlights} skipped duplicates)</div>
            ${res.total_vocab ? `<div><strong>${res.new_vocab}</strong> new vocab word${res.new_vocab === 1 ? "" : "s"} (${res.duplicate_vocab} skipped)</div>` : ""}
          </div>
          ${(res.matched_books || []).length ? `<div class="nb-imp-sec"><strong>Matched on shelf (${res.matched_books.length})</strong><ul>${res.matched_books.slice(0, 8).map((b) => `<li>${esc(b.title)} (${b.count})</li>`).join("")}</ul></div>` : ""}
          ${(res.unmatched_books || []).length ? `<div class="nb-imp-sec"><strong>Unlinked / External (${res.unmatched_books.length})</strong><ul>${res.unmatched_books.slice(0, 8).map((b) => `<li>${esc(b.title)} (${b.count})</li>`).join("")}</ul></div>` : ""}`;
        $("#nb-imp-confirm").hidden = (res.new_highlights + res.new_vocab) === 0;
      } else {
        toast(`Imported ${res.new_highlights} highlight${res.new_highlights === 1 ? "" : "s"}${res.new_vocab ? ` + ${res.new_vocab} vocab word${res.new_vocab === 1 ? "" : "s"}` : ""}${res.wishlisted ? ` · ${res.wishlisted} added to wishlist` : ""}`, "ok");
        $("#nb-import-dialog").close();
        loadNotebook(activeTab);
      }
    } catch (err) {
      $("#nb-imp-error").textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  }

  $("#nb-imp-preview-btn")?.addEventListener("click", () => runImport(true));
  $("#nb-imp-confirm")?.addEventListener("click", () => runImport(false));

  /* ---------- Pagination helper ---------- */
  function renderPager(sel, total, offset, limit, onPage) {
    const el = $(sel);
    if (!el) return;
    if (total <= limit) { el.innerHTML = ""; return; }
    const page = Math.floor(offset / limit) + 1;
    const pages = Math.ceil(total / limit);
    el.innerHTML = `<button type="button" class="btn-ghost" data-pg="prev" ${offset <= 0 ? "disabled" : ""}>← Prev</button>`
      + `<span class="result-sub">Page ${page} of ${pages}</span>`
      + `<button type="button" class="btn-ghost" data-pg="next" ${offset + limit >= total ? "disabled" : ""}>Next →</button>`;
    el.querySelector('[data-pg="prev"]')?.addEventListener("click", () => onPage(Math.max(0, offset - limit)));
    el.querySelector('[data-pg="next"]')?.addEventListener("click", () => onPage(offset + limit));
  }

  /* ---------- Wire toolbar events ---------- */
  document.querySelectorAll(".nb-tab").forEach((b) => {
    b.onclick = () => {
      setTab(b.dataset.nbTab);
      if (showView) showView(b.dataset.nbTab);
    };
  });
  $("#nb-hl-search")?.addEventListener("input", () => {
    clearTimeout(hlSearchTimer);
    hlSearchTimer = setTimeout(() => { hlOffset = 0; loadHighlights(); }, 220);
  });
  ["#nb-hl-source", "#nb-hl-member", "#nb-hl-color", "#nb-hl-kind", "#nb-hl-review-state", "#nb-hl-fav"].forEach((s) => {
    $(s)?.addEventListener("change", () => { hlOffset = 0; loadHighlights(); });
  });
  $("#nb-vocab-search")?.addEventListener("input", () => {
    clearTimeout(vocabSearchTimer);
    vocabSearchTimer = setTimeout(() => { vocabOffset = 0; loadVocab(); }, 220);
  });
  $("#nb-vocab-state")?.addEventListener("change", () => { vocabOffset = 0; loadVocab(); });
  $("#nb-vocab-book")?.addEventListener("change", () => { vocabOffset = 0; loadVocab(); });
  $("#nb-add-word-btn")?.addEventListener("click", () => openVocabDialog(null));
  $("#nb-export-md")?.addEventListener("click", () => {
    const p = highlightFilterParams(); p.set("format", "markdown");
    location.assign(`/api/notebook/export?${p.toString()}`);
  });
  $("#nb-export-obsidian")?.addEventListener("click", () => {
    const p = highlightFilterParams(); p.set("format", "obsidian");
    location.assign(`/api/notebook/export?${p.toString()}`);
  });
  $("#nb-export-json")?.addEventListener("click", () => {
    const p = highlightFilterParams(); p.set("format", "json");
    location.assign(`/api/notebook/export?${p.toString()}`);
  });
  const vocabExportUrl = (fmt) => {
    const q = encodeURIComponent(($("#nb-vocab-search")?.value || "").trim());
    const t = encodeURIComponent(vocabTag || "");
    const st = encodeURIComponent($("#nb-vocab-state")?.value || "");
    const bid = encodeURIComponent($("#nb-vocab-book")?.value || "");
    return `/api/vocab/export?format=${fmt}&q=${q}&tag=${t}&state=${st}${bid ? `&book_id=${bid}` : ""}`;
  };
  $("#nb-vocab-export-anki")?.addEventListener("click", () => {
    location.assign(vocabExportUrl("anki"));
  });
  $("#nb-vocab-export-csv")?.addEventListener("click", () => {
    location.assign(vocabExportUrl("csv"));
  });
  $("#nb-vocab-export-json")?.addEventListener("click", () => {
    location.assign(vocabExportUrl("json"));
  });
  document.querySelectorAll("[data-rv-filter]").forEach((b) => {
    b.onclick = () => {
      reviewFilter = b.dataset.rvFilter || "all";
      document.querySelectorAll("[data-rv-filter]").forEach((x) => x.classList.toggle("active", x === b));
      reviewIdx = 0; vocabRevealed = false; renderReviewCard();
    };
  });
  $("#nb-rs-toggle")?.addEventListener("click", () => {
    const panel = $("#nb-rs-panel");
    if (panel) panel.hidden = !panel.hidden;
  });

  function setBookFilter(bookId) {
    pendingBookFilter = bookId ? `book:${bookId}` : "";
  }

  return { loadNotebook, loadHomeReview, setTab, setBookFilter, refreshDueBadge };
}
