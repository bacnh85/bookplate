/* Shelf frontend — vanilla JS, no build step. */
import { lsGet, lsSet, fmtBytes, safeHttpUrl, toast, nextSeriesNumber } from "/js/utils.js?v=2";
import { appendInlineMd, renderMarkdownDOM } from "/js/markdown.js?v=1";
import { initNotebook } from "/js/notebook.js?v=3";
import {
  STORE_EXTS,
  STORE_MAX_EMPTY_SKIPS,
  validateStoreExt,
  rowSource,
  filterNewStoreRows,
  normalizeTotalPages,
  formatStoreStatus,
  formatPartialErrors,
} from "/js/store_feed.js?v=2";

const $ = (s) => document.querySelector(s);

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}), "X-Requested-With": "fetch" };
  if (opts.json) { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); }
  const r = await fetch(path, { credentials: "same-origin", ...opts, headers });
  if (r.status === 401 && !path.startsWith("/api/auth") && !opts.noLogout) { logout(); throw new Error("signed out"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) { const err = new Error(data.detail || r.statusText); err.status = r.status; throw err; }
  return data;
}

async function logout() {
  try { await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin", headers: { "X-Requested-With": "fetch" } }); } catch { /* best-effort */ }
  try {
    localStorage.removeItem("token");
    localStorage.removeItem("logged_in");
    localStorage.removeItem("ai-history");
    localStorage.removeItem("findSource");
    localStorage.removeItem("storeExt");
    localStorage.removeItem("storeLang");
    for (const k of Object.keys(localStorage)) {
      if (k.startsWith("progress-")) localStorage.removeItem(k);
    }
  } catch {}
  try { await caches?.delete?.("bookplate-api-v1"); } catch {}
  try { navigator.serviceWorker?.controller?.postMessage({ type: "CLEAR_API_CACHE" }); } catch {}
  location.reload();
}

/* ---------- xhr helper (fetch can't report upload/download progress) ---------- */
function xhr(method, path, { body, responseType, onProgress, uploadProgress } = {}) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open(method, path);
    x.withCredentials = true;
    x.setRequestHeader("X-Requested-With", "fetch");
    if (responseType) x.responseType = responseType;
    if (onProgress) x.onprogress = (e) => onProgress(e.loaded, e.total);
    if (uploadProgress) x.upload.onprogress = (e) => uploadProgress(e.loaded, e.total);
    x.onload = () => {
      if (x.status === 401 && !path.startsWith("/api/auth")) { logout(); return reject(new Error("signed out")); }
      if (x.status >= 200 && x.status < 300) {
        if (x.responseType === "blob") return resolve(x.response);
        let data = {};
        try { data = JSON.parse(x.responseText); } catch { /* empty body */ }
        return resolve(data);
      }
      let detail = x.statusText;
      try { detail = JSON.parse(x.responseText).detail || detail; } catch { /* not JSON */ }
      reject(new Error(detail));
    };
    x.onerror = () => reject(new Error("network error"));
    x.send(body);
  });
}

/* ---------- theme (auto / day / sepia / night — tokens shared with the reader) ---------- */
const THEME_CYCLE = ["auto", "day", "sepia", "night"];
const THEME_NAMES = { day: "Day", sepia: "Sepia", night: "Night", auto: "Auto" };
const readTheme = () => {  // storage can be blocked (SecurityError) — never trust stored values
  try {
    const t = localStorage.getItem("theme");
    return THEME_CYCLE.includes(t) ? t : "auto";
  } catch { return "auto"; }
};
function applyTheme() {  // "auto" resolves to the OS preference; data-theme carries the resolved value
  const t = readTheme();
  document.body.dataset.theme = t === "auto"
    ? (matchMedia("(prefers-color-scheme: dark)").matches ? "night" : "day")
    : t;
  $("#theme-btn").textContent = THEME_NAMES[t];
}
$("#theme-btn").onclick = () => {
  const next = THEME_CYCLE[(THEME_CYCLE.indexOf(readTheme()) + 1) % THEME_CYCLE.length];
  try { localStorage.setItem("theme", next); } catch { /* blocked: session-only theme */ }
  applyTheme();
};
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", applyTheme);
applyTheme();

let me_kindle = false;
let me_id = null;
let adminTab = "devices";
let docsTab = "api", docsLoaded = false;
let zhPage = 1, zhTotal = 1;
let me_sources = { zlib: false, libgen: false, zlib_domain: "", libgen_mirrors: [] };
let me_devices = [], me_role = "";
let me_email = "", me_smtp_ready = false;
let me_has_password = true, me_oidc_linked = false, me_oidc_enabled = false, me_oidc_name = "Pocket ID";

/* ---------- transfer stack (upload progress) ---------- */
function transferCard(name) {
  const el = document.createElement("div");
  el.className = "transfer";
  el.innerHTML = `<div class="transfer-name">${esc(name)}</div>
    <div class="bar"><div class="bar-fill" style="width:0%"></div></div>
    <div class="transfer-state"></div>`;
  $("#transfers").append(el);
  const fill = el.querySelector(".bar-fill"), state = el.querySelector(".transfer-state"), bar = el.querySelector(".bar");
  return {
    percent(p) { bar.classList.remove("indeterminate"); fill.style.width = `${p}%`; state.textContent = `${p}%`; },
    indeterminate(text) { bar.classList.add("indeterminate"); state.textContent = text; },
    done(text) { this.percent(100); state.textContent = text; setTimeout(() => el.remove(), 4000); },
    fail(text) { el.classList.add("failed"); bar.classList.remove("indeterminate"); fill.style.width = "100%"; state.textContent = text; },
  };
}

/* ---------- auth ---------- */
let registerMode = false;
async function loadAuthConfig() {
  try {
    const cfg = await api("/api/auth/config");
    const name = cfg.oidc_name || "Pocket ID";
    $("#auth-oidc-btn").textContent = `Sign in with ${name}`;
    $("#auth-sso").hidden = !cfg.oidc_enabled;
    $("#auth-form").hidden = !cfg.local_login;
    $("#auth-divider").hidden = !(cfg.local_login && cfg.oidc_enabled);
    $("#auth-toggle").hidden = cfg.registration === "closed";
  } catch { /* offline or unreachable: keep local form visible */ }
}
$("#auth-toggle").onclick = () => {
  registerMode = !registerMode;
  $("#auth-email").hidden = !registerMode;
  if (!registerMode) $("#auth-email").value = "";
  $("#auth-submit").textContent = registerMode ? "Create account" : "Sign in";
  $("#auth-toggle").textContent = registerMode ? "Have an account? Sign in" : "New here? Create an account";
};
$("#auth-form").onsubmit = async (e) => {
  e.preventDefault();
  $("#auth-error").textContent = "";
  $("#auth-ok").hidden = true;
  $("#auth-ok").textContent = "Account created — waiting for admin approval.";
  $("#auth-submit").disabled = true;
  try {
    const fn = registerMode ? "/api/auth/register" : "/api/auth/login";
    const payload = { username: $("#auth-user").value, password: $("#auth-pass").value };
    if (registerMode) payload.email = $("#auth-email").value.trim();
    const res = await api(fn, {
      method: "POST",
      json: payload,
    });
    if (res.status === "pending") {  // registered, awaiting approval — no token yet
      $("#auth-email").value = "";
      $("#auth-ok").hidden = false;
      $("#auth-submit").disabled = false;  // else the form locks until a reload
      return;
    }
    try { localStorage.setItem("logged_in", "1"); } catch {}
    boot();
  } catch (err) { $("#auth-error").textContent = err.message; }
  $("#auth-submit").disabled = false;
};

/* ---------- shelf ---------- */
const esc = (s) => String(s ?? "").replace(/[&<>'"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" }[c]));
document.querySelectorAll("[data-close-dialog]").forEach((b) => {
  b.onclick = () => b.closest("dialog")?.close(b.dataset.closeDialog || "cancel");
});

/* ---------- library views (All / format filter / collection) ---------- */
let shelfFilter = null;  // null = All; "books" | "pdf" | "cbz"
const EXT_GROUPS = { all: null, books: ["epub", "mobi", "azw", "azw3", "prc", "fb2"], pdf: ["pdf"], cbz: ["cbz"] };
const FILTER_NAMES = { all: "All", books: "Books", pdf: "PDFs", cbz: "Comics" };
const STATUS_NAMES = { want: "Want to read", reading: "Reading", read: "Read", dnf: "Did not finish" };
let metaFilter = null;  // null = any; "want" | "reading" | "read" | "dnf" | "rated"

const adopted = new Set();  // legacy localStorage progress already offered to the server

let selectMode = false;
const selectedIds = new Set();
function updateBulkBar() {
  const eligible = currentView === "library" && metaFilter !== "series";
  $("#bulk-toggle").hidden = !eligible;
  if (!eligible && selectMode) { selectMode = false; selectedIds.clear(); }
  const showBar = selectMode && eligible;
  $("#bulk-bar").hidden = !showBar;
  $("#bulk-toggle").classList.toggle("active", selectMode);
  $("#bulk-toggle").textContent = selectMode ? "Cancel select" : "Select";
  $("#bulk-count").textContent = `${selectedIds.size} selected`;
  const none = selectedIds.size === 0;
  $("#bulk-status").disabled = none;
  $("#bulk-col").disabled = none;
  $("#bulk-del").disabled = none;
}

function bookTile(b) {
  const el = document.createElement("article");
  el.className = "tile";
  el.dataset.id = String(b.id);
  el.tabIndex = 0;
  el.setAttribute("role", "button");
  el.setAttribute("aria-label", b.title || "Book");
  if (selectMode && selectedIds.has(b.id)) el.classList.add("selected");
  let pct = b.progress_pct;
  if (pct == null) {  // pre-upgrade progress lived in this browser — show + adopt it
    pct = parseInt(lsGet(`progress-${b.id}-pct`), 10) || null;
    if (pct != null && !adopted.has(b.id)) {
      adopted.add(b.id);
      api(`/api/books/${b.id}/progress`, { method: "PUT", json: { cfi: "", pct } }).catch(() => {});
    }
  }
  const isNew = pct == null
    && (Date.now() - Date.parse(String(b.created_at).replace(" ", "T") + "Z")) / 864e5 < 14;
  const progress =
    pct == null ? (isNew ? `<span class="tile-new">New</span>` : "") :
    pct >= 100 ? `<span class="tile-progress">Finished</span>` :
    `<span class="tile-progress">${pct}%</span>`;
  const STATUS_GLYPH = { want: "＋", reading: "📖", read: "✓", dnf: "✕" };
  const glyph = b.status && STATUS_GLYPH[b.status] ? `<span class="tile-status" title="${esc(STATUS_NAMES[b.status])}">${STATUS_GLYPH[b.status]}</span>` : "";
  const starText = b.rating ? ("★".repeat(Math.floor(b.rating)) + (b.rating % 1 ? "½" : "")) : "";
  const stars = b.rating ? `<span class="tile-rating" title="${b.rating}/5">${starText}</span>` : "";
  const fmtPill = b.alt_formats?.length
    ? `<span class="tile-formats" title="${esc([b.ext, ...b.alt_formats.map((f) => f.ext)].map((e) => (e || "").toUpperCase()).join(", "))}">${esc((b.ext || "").toUpperCase())} +${b.alt_formats.length}</span>`
    : "";
  const rowText = `<div class="tile-text" title="${esc(b.title)}"><span class="tile-title">${esc(b.title)}</span><span class="tile-author">${esc(b.authors || "")}</span></div>`;
  const selCheck = selectMode
    ? `<span class="tile-check" aria-hidden="true">${selectedIds.has(b.id) ? "✓" : ""}</span>`
    : "";
  el.innerHTML = `
    <div class="cover" title="${esc(b.title)}">
      ${selCheck}
      <div class="spine-title">${esc(b.title)}</div>
      ${b.cover_ext ? `<img loading="lazy" src="/api/books/${b.id}/cover?v=${b.cover_v ?? 0}" alt="">` : ""}
    </div>
    ${rowText}
    <div class="tile-meta">${glyph}${stars}${fmtPill}${progress}
      <button class="tile-more" type="button" aria-haspopup="menu" aria-label="Actions — ${esc(b.title)}">⋯</button>
    </div>`;
  el.querySelector(".cover img")?.addEventListener("error", (e) => e.currentTarget.remove());
  const activate = () => {
    if (selectMode) {
      if (selectedIds.has(b.id)) selectedIds.delete(b.id);
      else selectedIds.add(b.id);
      el.classList.toggle("selected", selectedIds.has(b.id));
      const chk = el.querySelector(".tile-check");
      if (chk) chk.textContent = selectedIds.has(b.id) ? "✓" : "";
      updateBulkBar();
    } else {
      openReader(b.id);
    }
  };
  el.querySelector(".cover").onclick = activate;
  el.querySelector(".tile-text").onclick = activate;
  el.onkeydown = (e) => {
    if (e.target.closest(".tile-more")) return;
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); activate(); }
  };
  if (b.cover_color) el.querySelector(".cover").style.setProperty("--cover-c", b.cover_color);
  el.querySelector(".tile-more").onclick = (e) => { e.stopPropagation(); openMenu(bookMenuItems(b), e.currentTarget); };
  return el;
}

function fillTiles(box, books) {
  box.innerHTML = "";
  for (const b of books) box.append(bookTile(b));
}

const PAGE_LIMIT = 150;
let shelfShownCount = PAGE_LIMIT;
let groupEditions = lsGet("shelfGroupEditions") === "1";
function applyGroupEditions() {
  const btn = $("#group-editions-btn");
  if (!btn) return;
  btn.classList.toggle("active", groupEditions);
  btn.setAttribute("aria-pressed", String(groupEditions));
}
$("#group-editions-btn")?.addEventListener("click", () => {
  groupEditions = !groupEditions;
  lsSet("shelfGroupEditions", groupEditions ? "1" : "0");
  applyGroupEditions();
  rerenderView();
});
applyGroupEditions();

async function loadShelf(q = "", resetLimit = true) {
  if (resetLimit) shelfShownCount = PAGE_LIMIT;
  let books = [];
  let totalHdr = null;
  const grpParam = groupEditions ? "&group_editions=1" : "";
  const serverPaged = !q.trim() && !shelfFilter && !metaFilter && shelfSort === "recent" && shelfSortDir === "desc";
  if (serverPaged) {
    const r = await fetch(`/api/books?limit=${shelfShownCount}&offset=0${grpParam}`, {
      credentials: "same-origin", headers: { "X-Requested-With": "fetch" },
    });
    if (r.status === 401) { logout(); throw new Error("signed out"); }
    if (!r.ok) throw new Error(r.statusText);
    totalHdr = Number(r.headers.get("X-Total-Count") || "0") || null;
    books = await r.json();
  } else {
    books = await api(`/api/books?q=${encodeURIComponent(q)}${grpParam}`);
  }
  let filtered = shelfFilter ? books.filter((b) => EXT_GROUPS[shelfFilter].includes(b.ext)) : books;
  if (metaFilter) filtered = filtered.filter((b) =>
    metaFilter === "rated" ? b.rating > 0 : b.status === metaFilter);
  sortBooks(filtered);
  const totalCount = serverPaged && totalHdr != null ? totalHdr : filtered.length;
  const visible = serverPaged ? filtered : filtered.slice(0, shelfShownCount);
  const visIds = new Set(visible.map((x) => x.id));
  for (const id of [...selectedIds]) if (!visIds.has(id)) selectedIds.delete(id);
  $("#library-title").textContent = FILTER_NAMES[shelfFilter] || "All";
  $("#library-count").textContent = totalCount ? `${totalCount} item${totalCount > 1 ? "s" : ""}` : "";
  $("#shelf-empty").innerHTML = q ? `No results for “${esc(q)}”.`
    : `Nothing here yet.<small>Add books, or use the Book Store to pull them from Z-Library.</small>`;
  $("#shelf-empty").hidden = !!visible.length;
  fillTiles($("#grid"), visible);
  const moreNeeded = serverPaged ? (totalHdr != null && visible.length < totalHdr) : (filtered.length > visible.length);
  if (moreNeeded) {
    const more = document.createElement("button");
    more.type = "button";
    more.className = "btn-ghost load-more-btn";
    more.textContent = `Show more (${visible.length} of ${totalCount})`;
    more.onclick = () => { shelfShownCount += PAGE_LIMIT; loadShelf(q, false); };
    $("#grid").append(more);
  }
  updateBulkBar();
}

/* grid/list layout toggle — persisted, applies to the library grid only */
let shelfView = "grid";
try { shelfView = localStorage.getItem("shelfView") === "list" ? "list" : "grid"; } catch {}
function applyShelfView() {
  const list = shelfView === "list";
  $("#grid").classList.toggle("as-list", list);
  $("#view-grid").classList.toggle("active", !list);
  $("#view-list").classList.toggle("active", list);
  $("#view-grid").setAttribute("aria-pressed", String(!list));
  $("#view-list").setAttribute("aria-pressed", String(list));
}
for (const id of ["view-grid", "view-list"])
  $("#" + id).onclick = (e) => {
    shelfView = e.currentTarget.id === "view-list" ? "list" : "grid";
    try { localStorage.setItem("shelfView", shelfView); } catch { /* blocked: session-only layout */ }
    applyShelfView();
  };
applyShelfView();

/* sort menu — persisted, applied to the library grid (all + filters + collections) */
const SORT_NAMES = {
  recent: "Recent", title: "Title", author: "Author",
  progress: "Progress", rating: "Rating", year: "Year", last_read: "Last read",
};
const DEFAULT_DIRS = { recent: "desc", title: "asc", author: "asc", progress: "desc", rating: "desc", year: "desc", last_read: "desc" };
let shelfSort = "recent";
try { shelfSort = localStorage.getItem("shelfSort"); } catch {}
if (!SORT_NAMES[shelfSort]) shelfSort = "recent";
let shelfSortDir = lsGet("shelfSortDir") || DEFAULT_DIRS[shelfSort] || "asc";
function updateSortDirBtn() {
  const btn = $("#sort-dir-btn");
  if (!btn) return;
  btn.textContent = shelfSortDir === "desc" ? "↓" : "↑";
  btn.title = shelfSortDir === "desc" ? "Descending (click to flip)" : "Ascending (click to flip)";
}
updateSortDirBtn();
function sortBooks(books) {
  const sign = shelfSortDir === "desc" ? -1 : 1;
  const cmpStr = (a, b) => (a || "").localeCompare(b || "");
  const by = {
    recent: (a, b) => (a.created_at || "").localeCompare(b.created_at || "") || (a.id - b.id),
    title: (a, b) => cmpStr(a.norm_title || a.title, b.norm_title || b.title),
    author: (a, b) => cmpStr(a.authors, b.authors),
    progress: (a, b) => (a.progress_pct ?? -1) - (b.progress_pct ?? -1),
    rating: (a, b) => (a.rating ?? -1) - (b.rating ?? -1),
    year: (a, b) => (a.year ?? 0) - (b.year ?? 0),
    last_read: (a, b) => (a.progress_at || "").localeCompare(b.progress_at || ""),
  }[shelfSort];
  if (shelfSort === "recent" && shelfSortDir === "desc") return;  // keep backend order
  if (by) books.sort((a, b) => sign * by(a, b));
}
$("#sort-btn").onclick = (e) => openMenu(
  Object.keys(SORT_NAMES).map((key) => ({
    label: (shelfSort === key ? "✓ " : "") + SORT_NAMES[key],
    fn: () => {
      shelfSort = key;
      shelfSortDir = DEFAULT_DIRS[key] || "asc";
      try { localStorage.setItem("shelfSort", shelfSort); } catch { /* blocked: session-only sort */ }
      lsSet("shelfSortDir", shelfSortDir);
      updateSortDirBtn();
      rerenderView();
    },
  })), e.currentTarget);
$("#sort-dir-btn").onclick = () => {
  shelfSortDir = shelfSortDir === "desc" ? "asc" : "desc";
  lsSet("shelfSortDir", shelfSortDir);
  updateSortDirBtn();
  rerenderView();
};
$("#bulk-toggle").onclick = () => {
  selectMode = !selectMode;
  if (!selectMode) selectedIds.clear();
  rerenderView();
  updateBulkBar();
};
$("#bulk-done").onclick = () => {
  selectMode = false;
  selectedIds.clear();
  rerenderView();
  updateBulkBar();
};
$("#bulk-status").onchange = async (e) => {
  const v = e.target.value;
  e.target.value = "";
  if (!v || !selectedIds.size) return;
  try {
    const out = await api("/api/books/bulk", {
      method: "POST",
      json: { book_ids: [...selectedIds], action: "status", status: v === "__clear__" ? null : v },
    });
    toast(`Updated ${out.affected} book${out.affected === 1 ? "" : "s"}`, "ok");
    rerenderView();
  } catch (err) { toast(err.message, "error"); }
};
$("#bulk-col").onclick = () => { if (selectedIds.size) openBulkCollectionDialog([...selectedIds]); };
$("#bulk-del").onclick = async () => {
  if (!selectedIds.size) return;
  const n = selectedIds.size;
  if (!(await confirmDialog("Remove selected books", `Remove ${n} selected book${n === 1 ? "" : "s"} from your shelf?`))) return;
  try {
    const out = await api("/api/books/bulk", {
      method: "POST",
      json: { book_ids: [...selectedIds], action: "delete" },
    });
    for (const bid of selectedIds) clearOfflineBook(bid);
    selectedIds.clear();
    selectMode = false;
    toast(`Removed ${out.affected} book${out.affected === 1 ? "" : "s"}`, "ok");
    rerenderView();
    updateBulkBar();
  } catch (err) { toast(err.message, "error"); }
};

/* status filter chips (client-side, same pattern as the format chips) */
function renderMetaChips() {
  const wrap = $("#meta-chips");
  wrap.innerHTML = "";
  const activeKey = currentView === "authors" ? "authors" : (metaFilter || "");
  for (const [key, label] of [["", "Any status"], ["want", "Want"], ["reading", "Reading"],
                              ["read", "Read"], ["dnf", "DNF"], ["rated", "Rated ★"],
                              ["series", "Series"], ["authors", "Authors"]]) {
    if (key === "series") {
      const sep = document.createElement("span");
      sep.className = "chip-sep";
      wrap.append(sep);
    }
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip" + (activeKey === key ? " active" : "");
    chip.textContent = label;
    chip.onclick = () => {
      if (key === "authors") {
        metaFilter = "authors";
        show("authors");
        return;
      }
      metaFilter = key || null;
      if (currentView !== "library") {
        show("library");
        return;
      }
      $("#grid").hidden = key === "series";
      $("#series-groups").hidden = key !== "series";
      $("#author-groups").hidden = true;
      $("#author-hub").hidden = true;
      const grpBtn = $("#group-editions-btn");
      if (grpBtn) grpBtn.hidden = key === "series";
      renderMetaChips();
      key === "series" ? loadSeriesGroups() : loadShelf($("#search").value);
    };
    wrap.append(chip);
  }
}

let authorSeq = 0;
async function loadAuthors() {
  const seq = ++authorSeq;
  let authors;
  try { authors = await api("/api/authors"); } catch { return; }
  if (seq !== authorSeq || currentView !== "authors") return;
  $("#library-title").textContent = "Authors";
  $("#library-count").textContent = authors.length ? `${authors.length} author${authors.length === 1 ? "" : "s"}` : "";
  const box = $("#author-groups");
  box.innerHTML = "";
  $("#shelf-empty").hidden = !!authors.length;
  $("#shelf-empty").innerHTML = "No authors on your shelf.<small>Add books with author metadata to browse by author.</small>";
  if (!authors.length) return;
  const grid = document.createElement("div");
  grid.className = "author-grid";
  for (const a of authors) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "author-card";
    const cover = document.createElement("div");
    cover.className = "author-cover";
    const monogram = () => {
      const m = document.createElement("span");
      m.className = "author-monogram";
      m.textContent = (a.name || "?").slice(0, 1).toUpperCase();
      return m;
    };
    if (a.sample_book_id && a.cover_v != null) {
      const img = document.createElement("img");
      img.loading = "lazy";
      img.src = `/api/books/${a.sample_book_id}/cover?v=${a.cover_v}`;
      img.alt = "";
      img.addEventListener("error", () => { cover.innerHTML = ""; cover.append(monogram()); });
      cover.append(img);
    } else {
      cover.append(monogram());
    }
    const main = document.createElement("div");
    main.className = "author-card-main";
    const bits = [`${a.book_count} book${a.book_count === 1 ? "" : "s"}`];
    if (a.series_count) bits.push(`${a.series_count} series`);
    if (a.read_count) bits.push(`${a.read_count} read`);
    main.innerHTML = `<div class="author-name">${esc(a.name)}</div><div class="author-meta">${esc(bits.join(" · "))}</div>`;
    card.append(cover, main);
    card.onclick = () => openAuthorHub(a.name);
    grid.append(card);
  }
  box.append(grid);
}

function openAuthorHub(name) {
  const clean = (name || "").trim();
  if (!clean) return;
  currentAuthorName = clean;
  show("author");
}

let authorHubSeq = 0;
async function loadAuthorHub() {
  const seq = ++authorHubSeq;
  if (!currentAuthorName) { show("authors"); return; }
  let data;
  try {
    data = await api(`/api/authors/${encodeURIComponent(currentAuthorName)}`);
  } catch {
    if (seq === authorHubSeq) {
      toast("Author not found", "error");
      metaFilter = "authors";
      show("authors");
    }
    return;
  }
  if (seq !== authorHubSeq || currentView !== "author") return;
  $("#library-title").textContent = data.name;
  $("#library-count").textContent = `${data.stats.total} book${data.stats.total === 1 ? "" : "s"}`;
  $("#author-store-btn").textContent = `Search Store for ${data.name}`;
  const box = $("#author-hub");
  box.innerHTML = "";
  $("#shelf-empty").hidden = true;

  const statsEl = document.createElement("div");
  statsEl.className = "stats";
  const statPairs = [
    [String(data.stats.total), "Total books"],
    [String(data.stats.read), "Read"],
    [String(data.stats.reading), "Reading"],
    [data.stats.avg_rating != null ? `${data.stats.avg_rating} ★` : "—", "Avg rating"],
  ];
  for (const [num, lbl] of statPairs) {
    const st = document.createElement("div");
    st.className = "stat";
    st.innerHTML = `<div class="stat-num">${esc(num)}</div><div class="stat-label">${esc(lbl)}</div>`;
    statsEl.append(st);
  }
  box.append(statsEl);

  for (const s of data.series || []) {
    const sec = document.createElement("section");
    sec.className = "series-group";
    sec.innerHTML = `<h3>${esc(s.name)} <span class="result-sub">${s.books.length}</span></h3>`;
    const strip = document.createElement("div");
    strip.className = "strip";
    fillTiles(strip, s.books);
    sec.append(strip);
    box.append(sec);
  }

  if ((data.standalone || []).length) {
    const sec = document.createElement("section");
    sec.className = "author-standalone";
    sec.innerHTML = `<h3>Standalone <span class="result-sub">${data.standalone.length}</span></h3>`;
    const grid = document.createElement("div");
    grid.className = "grid";
    fillTiles(grid, data.standalone);
    sec.append(grid);
    box.append(sec);
  }
}

let seriesSeq = 0;
async function loadSeriesGroups() {
  const seq = ++seriesSeq;
  let groups;
  try { groups = await api("/api/series"); } catch { return; }
  if (seq !== seriesSeq || metaFilter !== "series" || currentView !== "library") return;
  $("#library-title").textContent = "Series";
  $("#library-count").textContent = groups.length ? `${groups.length} series` : "";
  const box = $("#series-groups");
  box.innerHTML = "";
  $("#shelf-empty").hidden = !!groups.length;
  $("#shelf-empty").innerHTML = "No series on your shelf.<small>Series metadata is read on upload (calibre/EPUB3/ComicInfo) or editable per book via the ⋯ menu.</small>";
  for (const g of groups) {
    const sec = document.createElement("section");
    sec.className = "series-group";
    const hdr = document.createElement("div");
    hdr.className = "series-hdr";
    const h3 = document.createElement("h3");
    h3.innerHTML = `${esc(g.series)} <span class="result-sub">${g.count}</span>`;
    hdr.append(h3);
    const nextNum = nextSeriesNumber(g.books);
    if (nextNum != null) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn-ghost series-find-btn";
      btn.textContent = `Find #${nextNum}`;
      btn.setAttribute("aria-label", `Find ${g.series} #${nextNum}`);
      btn.onclick = () => {
        if (me_sources.zlib || me_sources.libgen) {
          const q = `${g.series} ${nextNum}`.trim();
          show("store");
          $("#zlib-search").value = q;
          zlibSearch(q, 1);
        } else {
          const firstAuthor = g.books.find((b) => b.authors)?.authors || "";
          $("#wl-title").value = `${g.series} #${nextNum}`;
          $("#wl-authors").value = firstAuthor;
          $("#wl-isbn").value = "";
          $("#wl-notes").value = `Missing from ${g.series}`;
          show("wishlist");
          $("#wl-title").focus();
        }
      };
      hdr.append(btn);
    }
    sec.append(hdr);
    const strip = document.createElement("div");
    strip.className = "strip";
    fillTiles(strip, g.books);
    sec.append(strip);
    box.append(sec);
  }
}

async function setStatus(b, status) {  // status null = clear
  await api(`/api/books/${b.id}/meta`, { method: "PUT", json: { status: status || null } });
  rerenderView();
}

async function rateBook(b) {
  const input = await promptDialog(`Rate "${b.title}" (0.5–5 in 0.5 steps, or 0 to clear)`, b.rating ? String(b.rating) : "");
  if (input == null) return;
  const raw = input.trim();
  const parsed = raw === "" ? 0 : Number(raw);
  if (!Number.isFinite(parsed) || parsed < 0 || parsed > 5 || Math.round(parsed * 2) !== parsed * 2) {
    toast("Enter a rating from 0.5 to 5 in 0.5 steps (or 0 to clear).", "error");
    return;
  }
  await api(`/api/books/${b.id}/meta`, { method: "PUT", json: { rating: parsed || null } });
  rerenderView();
}

/* ---------- context menu (⋯ on tiles) ---------- */
const ctxMenu = $("#ctx-menu");
let ctxAnchor = null;

function openMenu(items, anchor) {
  ctxMenu.innerHTML = "";
  for (const it of items) {
    if (it === "sep") { const s = document.createElement("div"); s.className = "menu-sep"; ctxMenu.append(s); continue; }
    const btn = document.createElement("button");
    btn.type = "button";
    btn.setAttribute("role", "menuitem");
    btn.textContent = it.label;
    if (it.danger) btn.classList.add("danger");
    btn.onclick = () => { closeMenu(); it.fn(); };
    ctxMenu.append(btn);
  }
  ctxMenu.hidden = false;
  ctxAnchor = anchor;
  const r = anchor.getBoundingClientRect();
  const w = ctxMenu.offsetWidth, h = ctxMenu.offsetHeight;
  ctxMenu.style.left = `${Math.max(8, Math.min(r.right - w, innerWidth - w - 8))}px`;
  let y = r.bottom + 4;
  if (y + h > innerHeight - 8) y = Math.max(8, r.top - h - 4);
  ctxMenu.style.top = `${y}px`;
  ctxMenu.querySelector("button")?.focus();
}

function closeMenu() {
  if (ctxMenu.hidden) return;
  ctxMenu.hidden = true;
  ctxAnchor?.focus();
  ctxAnchor = null;
}
document.addEventListener("click", (e) => { if (!ctxMenu.contains(e.target)) closeMenu(); });
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeMenu();
});
ctxMenu.addEventListener("keydown", (e) => {
  const items = [...ctxMenu.querySelectorAll('[role="menuitem"]')];
  if (!items.length) return;
  const i = items.indexOf(document.activeElement);
  if (e.key === "ArrowDown") { e.preventDefault(); items[(i + 1) % items.length].focus(); }
  else if (e.key === "ArrowUp") { e.preventDefault(); items[(i - 1 + items.length) % items.length].focus(); }
  else if (e.key === "Home") { e.preventDefault(); items[0].focus(); }
  else if (e.key === "End") { e.preventDefault(); items[items.length - 1].focus(); }
});

const offlineIds = new Set();
const offlineFileUrl = (b) => b.ext === "pdf" ? `/api/books/${b.id}/file?reader=1` : `/api/books/${b.id}/file`;

async function refreshOfflineIds() {
  if (!("caches" in window)) return;
  try {
    const cache = await caches.open("bookplate-api-v1");
    const keys = await cache.keys();
    offlineIds.clear();
    for (const req of keys) {
      const m = /\/api\/books\/(\d+)\/file/.exec(new URL(req.url).pathname);
      if (m) offlineIds.add(+m[1]);
    }
  } catch {}
}

async function clearOfflineBook(bookId) {
  if (!("caches" in window)) return;
  try {
    const cache = await caches.open("bookplate-api-v1");
    await cache.delete(`/api/books/${bookId}/file`);
    await cache.delete(`/api/books/${bookId}/file?reader=1`);
    await cache.delete(`/api/books/${bookId}`);
    await cache.delete(`/api/books/${bookId}/annotations`);
  } catch {}
  offlineIds.delete(bookId);
}

async function toggleOfflineBook(b) {
  if (!("caches" in window)) { toast("Offline caching is unavailable in this browser context.", "error"); return; }
  if (offlineIds.has(b.id)) {
    await clearOfflineBook(b.id);
    toast("Removed offline copy");
    return;
  }
  try {
    const cache = await caches.open("bookplate-api-v1");
    const fileUrl = offlineFileUrl(b);
    const [fileRes, metaRes] = await Promise.all([
      fetch(fileUrl, { credentials: "same-origin" }),
      fetch(`/api/books/${b.id}`, { credentials: "same-origin" }),
    ]);
    if (!fileRes.ok || fileRes.status !== 200) throw new Error(`HTTP ${fileRes.status}`);
    if (!metaRes.ok || metaRes.status !== 200) throw new Error(`HTTP ${metaRes.status}`);
    await cache.put(fileUrl, fileRes);
    await cache.put(`/api/books/${b.id}`, metaRes);
    if (b.ext !== "pdf") {
      try {
        const annoRes = await fetch(`/api/books/${b.id}/annotations`, { credentials: "same-origin" });
        if (annoRes.ok && annoRes.status === 200) await cache.put(`/api/books/${b.id}/annotations`, annoRes);
      } catch {}
    }
    offlineIds.add(b.id);
    toast(`Saved "${b.title}" for offline reading`, "ok");
  } catch (err) {
    toast(`Save for offline failed: ${err.message}`, "error");
  }
}

function bookMenuItems(b) {
  const items = [
    { label: "Read", fn: () => openReader(b.id) },
    { label: "Details & Edit…", fn: () => openShelfDetail(b) },
    { label: "Download", fn: () => downloadBook(null, b) },
  ];
  if (b.ext === "epub")
    items.push({ label: "Download (updated metadata)", fn: () => downloadBook(null, b, true) });
  items.push(
    { label: offlineIds.has(b.id) ? "Remove offline copy" : "Save for offline", fn: () => toggleOfflineBook(b) },
  );
  if (me_kindle && ["epub", "pdf", "fb2"].includes(b.ext))
    items.push({ label: "Send to Kindle…", fn: () => sendToKindle(null, b) });
  if (me_role === "admin")
    items.push({ label: "Email to all users…", fn: () => openBroadcastDialog(b) });
  if (b.own) items.push({ label: "Share…", fn: () => shareBook(b) });
  for (const [key, label] of Object.entries(STATUS_NAMES))
    if (b.status !== key) items.push({ label: `Mark as ${label}`, fn: () => setStatus(b, key) });
  if (b.status) items.push({ label: "Clear status", fn: () => setStatus(b, null) });
  items.push({ label: b.rating ? `Change rating (${b.rating}/5)…` : "Rate…", fn: () => rateBook(b) });
  items.push("sep", { label: "Export notes", fn: () => downloadNotes(b.id) });
  items.push("sep", { label: "Add to Collection…", fn: () => openCollectionDialog(b) });
  if (b.own) items.push("sep",
    { label: "Move to Trash", danger: true, fn: async () => {
      await api(`/api/books/${b.id}?trash=1`, { method: "DELETE" });
      await clearOfflineBook(b.id);
      toast(`Moved "${b.title}" to Trash`);
      rerenderView();
    } },
    { label: "Remove from shelf", danger: true, fn: async () => {
      if (!(await confirmDialog("Remove from shelf", `Remove "${b.title}" permanently from your shelf?`))) return;
      await api(`/api/books/${b.id}`, { method: "DELETE" });
      await clearOfflineBook(b.id);
      rerenderView();
    } },
  );
  return items;
}

let searchTimer;
$("#search").oninput = (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    shelfFilter = null;  // search spans the whole library
    if (metaFilter === "series" || metaFilter === "authors") metaFilter = null;
    show("library", null, true);  // keepDrawer: don't yank the drawer out from under typing fingers
  }, 250);
};

/* ---------- shelf download (streamed with progress) ---------- */
async function downloadBook(btn, b, embedMeta = false) {
  if (btn?.disabled) return;
  if (btn) { btn.disabled = true; }
  try {
    const urlPath = `/api/books/${b.id}/file?dl=1${embedMeta ? "&embed_meta=1" : ""}`;
    const blob = await xhr("GET", urlPath, { responseType: "blob",
      onProgress: (done, total) => {
        if (btn) btn.textContent = total ? `${Math.round((done / total) * 100)}%` : "…";
      } });
    const a = document.createElement("a");
    const url = URL.createObjectURL(blob);
    a.href = url;
    a.download = `${b.title || "book"}.${b.ext}`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  } catch (err) {
    toast(`Download failed: ${err.message}`, "error");
  }
  if (btn) { btn.disabled = false; btn.textContent = "Download"; }
}

/* ---------- upload ---------- */
$("#upload-btn").onclick = () => $("#upload-dialog").showModal();
$("#upload-close").onclick = () => $("#upload-dialog").close();
$("#upload-dialog").addEventListener("click", (e) => {
  if (e.target === e.currentTarget) e.currentTarget.close();  // backdrop click
});

const dialog = $("#upload-dialog");
const isFileDrag = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
// a file drop anywhere on the page must never navigate — that destroys SPA
// state and aborts in-flight uploads
document.addEventListener("dragover", (e) => { if (isFileDrag(e)) e.preventDefault(); });
document.addEventListener("drop", (e) => { if (isFileDrag(e)) e.preventDefault(); });
// dropping anywhere on the open dialog is upload intent, not just the dropzone
dialog.addEventListener("dragover", (e) => { if (isFileDrag(e)) e.preventDefault(); });
dialog.addEventListener("drop", (e) => {
  if (!isFileDrag(e)) return;
  e.preventDefault();
  dialog.close();
  uploadFiles([...e.dataTransfer.files]);
});
const dropzone = $("#dropzone");
dropzone.onclick = () => $("#file-input").click();
dropzone.addEventListener("dragover", (e) => {
  if (!isFileDrag(e)) return;
  e.preventDefault();
  dropzone.classList.add("drag");
});
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("drag"));
dropzone.addEventListener("drop", (e) => {
  if (!isFileDrag(e)) return;
  e.preventDefault();
  e.stopPropagation();  // dialog-level drop handler must not double-upload
  dropzone.classList.remove("drag");
  dialog.close();
  uploadFiles([...e.dataTransfer.files]);
});
$("#file-input").onchange = (e) => {
  $("#upload-dialog").close();
  uploadFiles([...e.target.files]);
  e.target.value = "";
};

const ACCEPT_EXTS = $("#file-input").accept.split(",").map((s) => s.trim().toLowerCase().replace(/^\./, ""));

async function uploadFiles(files) {
  const good = [], bad = [];
  for (const f of files)
    (ACCEPT_EXTS.includes(f.name.split(".").pop().toLowerCase()) ? good : bad).push(f);
  if (bad.length) transferCard(bad.map((f) => f.name).join(", "))
    .fail(`unsupported format — allowed: ${ACCEPT_EXTS.join(", ")}`);
  for (const f of good) {  // sequential: gentler on the server, readable progress
    const card = transferCard(f.name);
    try {
      const fd = new FormData(); fd.append("file", f);
      const res = await xhr("POST", "/api/books", { body: fd, uploadProgress: (done, total) => {
        const p = total ? Math.round((done / total) * 100) : 0;
        if (p >= 100) card.indeterminate("Processing…");  // server-side metadata enrichment
        else card.percent(p);
      } });
      if (res.duplicate) card.done("Already on shelf ✓");
      else if (res.similar.length) card.done(`Added — note: "${res.similar[0].title}" may be the same book`);
      else card.done("Added ✓");
    } catch (err) { card.fail(err.message); }
  }
  rerenderView();  // stay in the current view (collection/home), don't jump to All
}

/* ---------- share (user + public links) ---------- */
let shareBookId = null;
let shareTarget = { type: "book", id: null, title: "" };

function setShareTab(tab) {
  const isPublic = tab === "public";
  $("#share-tab-user").classList.toggle("active", !isPublic);
  $("#share-tab-public").classList.toggle("active", isPublic);
  $("#share-tab-user").setAttribute("aria-selected", String(!isPublic));
  $("#share-tab-public").setAttribute("aria-selected", String(isPublic));
  $("#share-user-tab").hidden = isPublic;
  $("#share-public-tab").hidden = !isPublic;
  if (isPublic) loadPublicLinks();
}

function openPublicShareDialog(targetType, targetId, title = "", allowUserTab = true) {
  shareTarget = { type: targetType, id: targetId, title };
  shareBookId = targetType === "book" ? targetId : null;
  $("#share-dialog-title").textContent = targetType === "collection"
    ? `Public Link — ${title || "Collection"}`
    : `Share “${title || "Book"}”`;
  $("#share-tabs").hidden = !allowUserTab;
  $("#share-error").textContent = "";
  $("#share-user").value = "";
  $("#pl-error").textContent = "";
  $("#pl-label").value = "";
  $("#pl-password").value = "";
  $("#pl-max-dl").value = "";
  $("#pl-expires").value = "168";
  $("#pl-created").hidden = true;
  $("#pl-created-url").value = "";
  setShareTab(allowUserTab ? "user" : "public");
  $("#share-dialog").showModal();
}

function shareBook(b) {
  openPublicShareDialog("book", b.id, b.title, true);
}

$("#share-close").onclick = () => $("#share-dialog").close();
$("#share-tab-user").onclick = () => setShareTab("user");
$("#share-tab-public").onclick = () => setShareTab("public");

$("#share-form").onsubmit = async (e) => {
  e.preventDefault();
  const btn = e.submitter || $("#share-form [type=submit]");
  btn.disabled = true;
  try {
    await api(`/api/books/${shareBookId}/share`, { method: "POST", json: { username: $("#share-user").value } });
    $("#share-dialog").close();
    if (sdBook && sdBook.id === shareBookId && $("#shelf-detail-dialog").open) loadSdShares(shareBookId);
    toast("Book shared", "ok");
  } catch (err) { $("#share-error").textContent = err.message; }
  finally { btn.disabled = false; }
};

async function loadPublicLinks() {
  const box = $("#pl-links-list");
  if (!shareTarget.id) { box.innerHTML = ""; return; }
  box.innerHTML = `<p class="result-sub">Loading…</p>`;
  try {
    const links = await api(`/api/public-links?target_type=${encodeURIComponent(shareTarget.type)}&target_id=${encodeURIComponent(shareTarget.id)}`);
    box.innerHTML = "";
    if (!links.length) {
      box.innerHTML = `<p class="result-sub">No public links yet.</p>`;
      return;
    }
    for (const l of links) {
      const row = document.createElement("div");
      row.className = "admin-row pl-link-row";
      const info = document.createElement("div");
      info.className = "au-email";
      const title = l.label ? `${l.label} (${l.token_prefix}…)` : `${l.token_prefix}…`;
      const metaBits = [];
      if (l.has_password) metaBits.push("password");
      if (l.max_downloads != null) metaBits.push(`${l.download_count}/${l.max_downloads} dl`);
      else if (l.download_count) metaBits.push(`${l.download_count} dl`);
      if (l.expires_at) metaBits.push(`exp ${String(l.expires_at).slice(0, 16)} UTC`);
      if (l.revoked_at) metaBits.push("revoked");
      const titleEl = document.createElement("div");
      titleEl.className = "au-title";
      titleEl.textContent = title;
      const subEl = document.createElement("div");
      subEl.className = "result-sub";
      subEl.textContent = metaBits.join(" · ") || "Active";
      info.append(titleEl, subEl);
      row.append(info);
      if (!l.revoked_at) {
        const rev = document.createElement("button");
        rev.type = "button";
        rev.className = "btn-danger";
        rev.textContent = "Revoke";
        rev.onclick = async () => {
          rev.disabled = true;
          try {
            await api(`/api/public-links/${l.id}`, { method: "DELETE" });
            loadPublicLinks();
            toast("Public link revoked");
          } catch (err) { $("#pl-error").textContent = err.message; rev.disabled = false; }
        };
        row.append(rev);
      } else {
        const bdg = document.createElement("span");
        bdg.className = "badge badge-warn";
        bdg.textContent = "Revoked";
        row.append(bdg);
      }
      box.append(row);
    }
  } catch (err) {
    box.innerHTML = `<p class="error-line">${esc(err.message)}</p>`;
  }
}

$("#public-link-form").onsubmit = async (e) => {
  e.preventDefault();
  if (!shareTarget.id) return;
  $("#pl-error").textContent = "";
  const btn = $("#pl-create-btn");
  btn.disabled = true;
  const rawExp = $("#pl-expires").value.trim();
  const rawMax = $("#pl-max-dl").value.trim();
  const payload = {
    target_type: shareTarget.type,
    target_id: shareTarget.id,
    label: $("#pl-label").value.trim(),
    password: $("#pl-password").value,
    expires_hours: rawExp ? parseInt(rawExp, 10) : null,
    max_downloads: rawMax ? parseInt(rawMax, 10) : null,
  };
  try {
    const out = await api("/api/public-links", { method: "POST", json: payload });
    $("#pl-created-url").value = new URL(out.url, location.origin).href;
    $("#pl-created").hidden = false;
    $("#pl-password").value = "";
    loadPublicLinks();
    toast("Public link created", "ok");
  } catch (err) {
    $("#pl-error").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
};

$("#pl-copy-url").onclick = async () => {
  const url = $("#pl-created-url").value;
  if (!url) return;
  try {
    await navigator.clipboard.writeText(url);
    toast("Link copied", "ok");
  } catch {
    $("#pl-created-url").select();
    toast("Select and copy the URL");
  }
};

/* ---------- send to kindle ---------- */
let kindleBusy = false;
async function doKindleSend(b, device, fail) {
  if (kindleBusy) return false;
  kindleBusy = true;
  let err = null;
  try {
    await api(`/api/books/${b.id}/send-to-kindle`, { method: "POST", json: { device_id: device.id } });
  } catch (e) { err = e.message; fail?.(err); }
  finally { kindleBusy = false; }
  return !err;
}

async function sendToKindle(btn, b) {
  if (btn?.disabled) return;
  if (me_devices.length > 1) { renderKindleDialog(b); return; }
  if (!me_devices.length) { toast("Add a Kindle device first (Settings → Kindle devices).", "error"); return; }
  if (btn) { btn.disabled = true; btn.textContent = "Sending…"; }
  if (await doKindleSend(b, me_devices[0], (m) => toast(`Send failed: ${m}`, "error"))) {
    if (btn) {
      btn.textContent = "Sent ✓";
      setTimeout(() => { btn.disabled = false; btn.textContent = "Kindle"; }, 4000);
    }
  } else if (btn) {
    btn.disabled = false;
    btn.textContent = "Kindle";
  }
}

function renderKindleDialog(b) {
  const list = $("#kindle-device-list");
  list.innerHTML = "";
  $("#kindle-error").textContent = "";
  for (const d of me_devices) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "kindle-device";
    row.innerHTML = `<strong>${esc(d.label)}</strong><span class="result-sub">${esc(d.email)}</span>`;
    row.onclick = async () => {
      row.disabled = true;
      row.textContent = "Sending…";
      let msg = null;
      if (await doKindleSend(b, d, (m) => { msg = m; })) { $("#kindle-dialog").close(); return; }
      renderKindleDialog(b);
      $("#kindle-error").textContent = msg || "";
    };
    list.appendChild(row);
  }
  $("#kindle-dialog").showModal();
}
$("#kindle-close").onclick = () => $("#kindle-dialog").close();

/* ---------- admin email broadcast ---------- */
let bcBook = null, bcPollTimer = null, bcSeq = 0;
function stopBroadcastPoll() {
  if (bcPollTimer) { clearTimeout(bcPollTimer); bcPollTimer = null; }
}
$("#bc-close").onclick = () => $("#broadcast-dialog").close();
$("#broadcast-dialog").addEventListener("close", stopBroadcastPoll);

async function loadBroadcastPreview(bookId, target) {
  const seq = ++bcSeq;
  $("#bc-error").textContent = "";
  $("#bc-notice").hidden = true;
  $("#bc-preview-summary").textContent = "Checking recipients…";
  $("#bc-preview-details").hidden = true;
  $("#bc-send").disabled = true;
  try {
    const p = await api(`/api/admin/books/${bookId}/broadcast/preview?target=${encodeURIComponent(target)}`);
    if (seq !== bcSeq || !$("#broadcast-dialog").open) return;
    const notes = [];
    if (!p.smtp_ready) notes.push("SMTP gateway is not configured (Settings → App settings).");
    if (!p.size_ok) notes.push("File exceeds the 50 MB email attachment limit.");
    else if (p.size_warn_25mb) notes.push("File exceeds 25 MB — some email providers reject attachments over 25 MB.");
    if (!p.kindle_format_ok && target === "kindle")
      notes.push(`Kindle accepts only EPUB, PDF, and FB2 (this file is ${(p.ext || "").toUpperCase()}).`);
    else if (!p.kindle_format_ok && target === "both")
      notes.push(`Kindle devices are skipped for ${(p.ext || "").toUpperCase()} files; only user emails will be used.`);
    if (notes.length) {
      $("#bc-notice").textContent = notes.join(" ");
      $("#bc-notice").hidden = false;
    }
    $("#bc-preview-summary").textContent =
      `Will send to ${p.recipient_count} address${p.recipient_count === 1 ? "" : "es"}`
      + (p.skipped_users ? ` (${p.skipped_users} active user${p.skipped_users === 1 ? "" : "s"} without an address will be skipped)` : "")
      + ".";
    const list = $("#bc-preview-list");
    list.innerHTML = "";
    if (p.recipients.length || p.skipped.length) {
      $("#bc-preview-details").hidden = false;
      for (const r of p.recipients) {
        const line = document.createElement("div");
        line.textContent = `${r.username} — ${r.email} (${r.channel})`;
        list.append(line);
      }
      for (const s of p.skipped) {
        const line = document.createElement("div");
        line.textContent = `${s.username} — skipped (no matching address)`;
        list.append(line);
      }
    }
    $("#bc-send").disabled = !p.smtp_ready || !p.size_ok || p.recipient_count === 0
      || (target === "kindle" && !p.kindle_format_ok);
  } catch (err) {
    if (seq !== bcSeq) return;
    $("#bc-preview-summary").textContent = "";
    $("#bc-error").textContent = err.message;
  }
}

function openBroadcastDialog(b) {
  stopBroadcastPoll();
  bcBook = b;
  $("#bc-form").hidden = false;
  $("#bc-progress").hidden = true;
  $("#bc-error").textContent = "";
  $("#bc-target").value = "email";
  $("#bc-subject").value = b.title || "";
  $("#bc-message").value = "Sent from Bookplate.";
  $("#bc-book-info").textContent = [b.title || "Untitled", b.authors, (b.ext || "").toUpperCase(), b.size ? fmtBytes(b.size) : ""].filter(Boolean).join(" · ");
  $("#broadcast-dialog").showModal();
  loadBroadcastPreview(b.id, $("#bc-target").value);
}

$("#bc-target").onchange = () => {
  if (bcBook) loadBroadcastPreview(bcBook.id, $("#bc-target").value);
};

function renderBroadcastReport(job) {
  const doneCount = (job.sent_count || 0) + (job.failed_count || 0);
  const total = job.total_count || 0;
  const pct = total ? Math.round((doneCount / total) * 100) : 0;
  $("#bc-bar-fill").style.width = `${pct}%`;
  const parts = [
    `Status: ${job.status}`,
    `${job.sent_count || 0}/${total} sent`,
    job.failed_count ? `${job.failed_count} failed` : "",
    job.skipped_users ? `${job.skipped_users} skipped` : "",
    job.error ? job.error : "",
  ].filter(Boolean);
  $("#bc-status-line").textContent = parts.join(" · ");
  const box = $("#bc-results");
  box.innerHTML = "";
  for (const r of (job.recipients || [])) {
    const row = document.createElement("div");
    row.className = "admin-row";
    const info = document.createElement("div");
    info.className = "au-email";
    const title = document.createElement("div");
    title.className = "au-title";
    title.textContent = `${r.username || "user"} · ${r.email}`;
    info.append(title);
    if (r.error) {
      const sub = document.createElement("div");
      sub.className = "result-sub";
      sub.textContent = r.error;
      info.append(sub);
    }
    const ch = document.createElement("span");
    ch.className = "badge";
    ch.textContent = r.channel;
    const st = document.createElement("span");
    st.className = `badge ${r.status === "sent" ? "badge-ok" : r.status === "failed" ? "badge-danger" : "badge-warn"}`;
    st.textContent = r.status;
    row.append(info, ch, st);
    box.append(row);
  }
}

async function pollBroadcast(broadcastId) {
  stopBroadcastPoll();
  if (!$("#broadcast-dialog").open) return;
  try {
    const job = await api(`/api/admin/broadcasts/${broadcastId}`);
    if (!$("#broadcast-dialog").open) return;
    $("#bc-book-info").textContent = [job.book_title || "Book", (job.book_ext || "").toUpperCase(), `Target: ${job.target}`].filter(Boolean).join(" · ");
    renderBroadcastReport(job);
    if (job.status === "queued" || job.status === "sending") {
      bcPollTimer = setTimeout(() => pollBroadcast(broadcastId), 1500);
    } else if (adminTab === "settings") {
      loadAdminBroadcasts();
    }
  } catch (err) {
    $("#bc-status-line").textContent = err.message;
  }
}

function openBroadcastReport(broadcastId) {
  stopBroadcastPoll();
  bcBook = null;
  $("#bc-form").hidden = true;
  $("#bc-progress").hidden = false;
  $("#bc-status-line").textContent = "Loading broadcast report…";
  $("#bc-bar-fill").style.width = "0%";
  $("#bc-results").innerHTML = "";
  $("#broadcast-dialog").showModal();
  pollBroadcast(broadcastId);
}

$("#bc-form").onsubmit = async (e) => {
  e.preventDefault();
  if (!bcBook) return;
  const btn = $("#bc-send");
  btn.disabled = true;
  $("#bc-error").textContent = "";
  try {
    const job = await api(`/api/admin/books/${bcBook.id}/broadcast`, {
      method: "POST",
      json: {
        target: $("#bc-target").value,
        subject: $("#bc-subject").value.trim(),
        message: $("#bc-message").value.trim(),
      },
    });
    $("#bc-form").hidden = true;
    $("#bc-progress").hidden = false;
    $("#bc-results").innerHTML = "";
    renderBroadcastReport(job);
    pollBroadcast(job.id);
    toast("Broadcast queued", "ok");
  } catch (err) {
    $("#bc-error").textContent = err.message;
    btn.disabled = false;
  }
};

/* ---------- find (book store: z-library / libgen) ---------- */
/* ---------- navigation ---------- */
let currentView = "home";
let currentCollectionId = null;
let currentSmartShelfId = null;
let currentAuthorName = "";
const VIEW_ELS = { home: "#home-view", store: "#store-view", wishlist: "#wishlist-view", notebook: "#notebook-view", library: "#library-view", admin: "#admin-view", docs: "#docs-view" };
const LIBRARY_VIEWS = new Set(["library", "collection", "smart_shelf", "authors", "author"]);
let notebookTab = "highlights";
const notebook = initNotebook({
  api,
  esc,
  toast,
  openReader: (id, cfi = "") => openReader(id, cfi),
  showView: (tab) => {
    notebookTab = tab;
    syncHash("notebook");
  },
  confirmDialog,
});

function syncHash(view) {
  let h = "#home";
  if (view === "store") h = "#store";
  else if (view === "wishlist") h = "#wishlist";
  else if (view === "notebook") h = `#notebook/${notebookTab || "highlights"}`;
  else if (view === "docs") h = `#docs/${docsTab || "api"}`;
  else if (view === "admin") h = `#settings/${adminTab || "devices"}`;
  else if (view === "collection" && currentCollectionId != null) h = `#collection/${currentCollectionId}`;
  else if (view === "smart_shelf" && currentSmartShelfId != null) h = `#smart-shelf/${currentSmartShelfId}`;
  else if (view === "authors") h = "#authors";
  else if (view === "author" && currentAuthorName) h = `#author/${encodeURIComponent(currentAuthorName)}`;
  else if (view === "library") h = shelfFilter ? `#library/${shelfFilter}` : "#library";
  if (location.hash !== h) {
    try { history.replaceState(null, "", h); } catch {}
  }
}

function updateSidebarActive() {
  document.querySelectorAll(".side-link").forEach((b) => {
    const on = b.dataset.view === currentView
      && (currentView !== "library" || b.dataset.filter === (shelfFilter || "all"))
      && (currentView !== "collection" || +b.dataset.cid === currentCollectionId)
      && (currentView !== "smart_shelf" || +b.dataset.ssid === currentSmartShelfId);
    b.classList.toggle("active", on);
  });
}

function show(view, collectionId = null, keepDrawer = false, fromHash = false) {
  if (!keepDrawer) setDrawer(false);
  if (view !== "library" && view !== "authors" && (metaFilter === "series" || metaFilter === "authors")) metaFilter = null;
  if (view !== "library" && selectMode) { selectMode = false; selectedIds.clear(); }
  currentView = view;
  document.body.classList.toggle("view-store", view === "store");
  if (view === "collection" && collectionId != null) currentCollectionId = collectionId;
  if (view === "smart_shelf" && collectionId != null) currentSmartShelfId = collectionId;
  const elKey = LIBRARY_VIEWS.has(view) ? "library" : view;  // collection / smart shelf / authors share the library pane
  for (const [k, sel] of Object.entries(VIEW_ELS)) $(sel).hidden = k !== elKey;
  updateSidebarActive();
  const isSeries = view === "library" && metaFilter === "series";
  const isAuthors = view === "authors";
  const isAuthor = view === "author";
  $("#grid").hidden = isSeries || isAuthors || isAuthor;
  $("#series-groups").hidden = !isSeries;
  $("#author-groups").hidden = !isAuthors;
  $("#author-hub").hidden = !isAuthor;
  $("#library-view-actions").hidden = isAuthors || isAuthor;
  $("#sort-btn").hidden = view === "smart_shelf";
  $("#sort-dir-btn").hidden = view === "smart_shelf";
  const grpBtn = $("#group-editions-btn");
  if (grpBtn) grpBtn.hidden = view !== "library" || isSeries || isAuthors;
  $("#collection-actions").hidden = view !== "collection";
  $("#smart-shelf-actions").hidden = view !== "smart_shelf";
  $("#author-actions").hidden = !isAuthor;
  $("#meta-chips").hidden = view !== "library" && !isAuthors;
  updateBulkBar();
  if (!fromHash) syncHash(view);
  if (view === "library" || isAuthors) renderMetaChips();
  if (view === "home") loadHome();
  else if (view === "store") showStore();
  else if (view === "wishlist") loadWishlist();
  else if (view === "notebook") notebook.loadNotebook(notebookTab);
  else if (view === "library") (isSeries ? loadSeriesGroups() : loadShelf($("#search").value));
  else if (view === "collection") loadCollection();
  else if (view === "smart_shelf") loadSmartShelf();
  else if (view === "authors") loadAuthors();
  else if (view === "author") loadAuthorHub();
  else if (view === "admin") setAdminTab(adminTab, fromHash);
  else if (view === "docs") setDocsTab(docsTab);
  if (view !== "store") {
    syncStoreHeaderHeight();
    updateStoreScrollChrome();
  }
}

function routeFromHash() {
  const h = (location.hash || "").replace(/^#/, "");
  if (!h || h === "home") { show("home", null, false, true); return true; }
  if (h === "store") { show("store", null, false, true); return true; }
  if (h === "wishlist") { show("wishlist", null, false, true); return true; }
  if (h === "notebook" || h.startsWith("notebook/")) {
    const sub = h.split("/")[1] || "highlights";
    notebookTab = ["highlights", "club", "vocab", "review"].includes(sub) ? sub : "highlights";
    show("notebook", null, false, true);
    return true;
  }
  if (h === "authors") { metaFilter = "authors"; show("authors", null, false, true); return true; }
  if (h.startsWith("author/")) {
    const raw = h.slice("author/".length);
    let name = "";
    try { name = decodeURIComponent(raw); } catch { name = raw; }
    if (name.trim()) { currentAuthorName = name.trim(); show("author", null, false, true); return true; }
  }
  if (h.startsWith("smart-shelf/")) {
    const sid = parseInt(h.split("/")[1], 10);
    if (sid > 0) { show("smart_shelf", sid, false, true); return true; }
  }
  if (h === "library" || h.startsWith("library/")) {
    const sub = h.split("/")[1] || "";
    shelfFilter = EXT_GROUPS[sub] ? sub : null;
    show("library", null, false, true);
    return true;
  }
  if (h.startsWith("collection/")) {
    const cid = parseInt(h.split("/")[1], 10);
    if (cid > 0) { show("collection", cid, false, true); return true; }
  }
  if (h === "settings" || h.startsWith("settings/")) {
    const tab = h.split("/")[1] || "devices";
    adminTab = VALID_ADMIN_TABS.includes(tab) ? tab : "devices";
    show("admin", null, false, true);
    return true;
  }
  if (h === "docs" || h.startsWith("docs/")) {
    const doc = h.split("/")[1] || "api";
    docsTab = VALID_DOCS_TABS.includes(doc) ? doc : "api";
    show("docs", null, false, true);
    return true;
  }
  return false;
}
addEventListener("hashchange", () => { if (window.__booted) routeFromHash(); });

function rerenderView() {
  if (currentView === "home") loadHome();
  else if (currentView === "wishlist") loadWishlist();
  else if (currentView === "notebook") notebook.loadNotebook(notebookTab);
  else if (currentView === "library") (metaFilter === "series" ? loadSeriesGroups() : loadShelf($("#search").value));
  else if (currentView === "collection") loadCollection();
  else if (currentView === "smart_shelf") loadSmartShelf();
  else if (currentView === "authors") loadAuthors();
  else if (currentView === "author") loadAuthorHub();
}

document.querySelectorAll(".side-link[data-view]").forEach((b) => {
  b.onclick = () => {
    if (b.dataset.view === "library") {
      shelfFilter = b.dataset.filter === "all" ? null : b.dataset.filter;
      if (metaFilter === "series" || metaFilter === "authors") metaFilter = null;
    }
    show(b.dataset.view, b.dataset.cid ? +b.dataset.cid : null);
  };
});
$("#tab-settings").onclick = () => show("admin");
$("#author-back-btn").onclick = () => { metaFilter = "authors"; show("authors"); };
$("#author-store-btn").onclick = () => {
  const q = currentAuthorName || $("#library-title").textContent || "";
  $("#zlib-search").value = q;
  show("store");
  if (q.trim() && (me_sources.zlib || me_sources.libgen)) zlibSearch(q.trim(), 1);
};

/* ---------- mobile drawer ---------- */
const sidebar = $(".sidebar"), scrim = $("#scrim"), menuBtn = $("#menu-btn");
function setDrawer(open) {
  const wasOpen = sidebar.classList.contains("open");
  sidebar.classList.toggle("open", open);
  scrim.hidden = !open;
  menuBtn.setAttribute("aria-expanded", String(open));
  if (open && !wasOpen) {
    sidebar.querySelector(".side-link")?.focus();
  } else if (!open && wasOpen && sidebar.contains(document.activeElement)) {
    menuBtn.focus();
  }
}
menuBtn.onclick = () => setDrawer(!sidebar.classList.contains("open"));
scrim.onclick = () => setDrawer(false);
document.addEventListener("keydown", (e) => {
  if (!sidebar.classList.contains("open")) return;
  if (e.key === "Escape") { setDrawer(false); return; }
  if (e.key === "Tab") {
    const focusables = [...sidebar.querySelectorAll('button:not([hidden]):not(:disabled), a[href], input:not([hidden]):not(:disabled)')];
    if (!focusables.length) return;
    const first = focusables[0], last = focusables[focusables.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }
});

/* ---------- collections ---------- */
let collections = [];

async function loadCollections() {
  try { collections = await api("/api/collections"); }
  catch { return; }  // signed out
  const box = $("#side-collections");
  box.innerHTML = "";
  for (const c of collections) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "side-link";
    btn.dataset.view = "collection";
    btn.dataset.cid = c.id;
    const pill = !c.own ? `<span class="badge col-shared-pill">Shared</span>` : "";
    if (!c.own && c.shared_by) btn.title = `Shared by ${c.shared_by}`;
    btn.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01"/></svg><span class="col-side-name">${esc(c.name)}</span>${pill}`;
    btn.onclick = () => show("collection", c.id);
    box.append(btn);
  }
  updateSidebarActive();
}

async function loadCollection() {
  try {
    const c = await api(`/api/collections/${currentCollectionId}`);
    const isOwn = !!c.own;
    $("#collection-share").hidden = !isOwn;
    $("#collection-rename").hidden = !isOwn;
    $("#collection-delete").hidden = !isOwn;
    const books = c.books.slice();
    sortBooks(books);
    $("#library-title").textContent = c.name;
    const countTxt = c.books.length ? `${c.books.length} item${c.books.length > 1 ? "s" : ""}` : "";
    const sharedTxt = !isOwn && c.shared_by ? `Shared by ${c.shared_by}` : "";
    $("#library-count").textContent = [countTxt, sharedTxt].filter(Boolean).join(" · ");
    $("#shelf-empty").innerHTML = `No books in this collection.<small>Use the ⋯ menu on a book cover to add it.</small>`;
    $("#shelf-empty").hidden = !!c.books.length;
    fillTiles($("#grid"), books);
  } catch {  // deleted elsewhere or not ours — fall back to All
    show("library");
  }
}

function promptDialog(title, initial = "") {
  return new Promise((resolve) => {
    const dlg = $("#prompt-dialog");
    dlg.returnValue = "";
    $("#prompt-title").textContent = title;
    $("#prompt-input").value = initial;
    const onClose = () => { dlg.removeEventListener("close", onClose); resolve(dlg.returnValue === "ok" ? $("#prompt-input").value.trim() : null); };
    dlg.addEventListener("close", onClose);
    dlg.showModal();
    $("#prompt-input").focus();
  });
}

function confirmDialog(title, body = "", okLabel = "Remove") {
  return new Promise((resolve) => {
    const dlg = $("#confirm-dialog");
    dlg.returnValue = "";
    $("#confirm-title").textContent = title;
    $("#confirm-body").textContent = body;
    $("#confirm-body").hidden = !body;
    $("#confirm-ok").textContent = okLabel;
    const onClose = () => { dlg.removeEventListener("close", onClose); resolve(dlg.returnValue === "ok"); };
    dlg.addEventListener("close", onClose);
    dlg.showModal();
    $("#confirm-ok").focus();
  });
}

$("#nav-new-collection").onclick = async () => {
  const name = await promptDialog("New collection");
  if (!name) return;
  try {
    const c = await api("/api/collections", { method: "POST", json: { name } });
    await loadCollections();
    show("collection", c.id);
  } catch (e) { toast(e.message, "error"); }
};

$("#collection-rename").onclick = async () => {
  const c = collections.find((x) => x.id === currentCollectionId);
  if (!c) return;
  const name = await promptDialog("Rename collection", c.name);
  if (!name || name === c.name) return;
  try {
    await api(`/api/collections/${c.id}`, { method: "PATCH", json: { name } });
    loadCollections();
    loadCollection();
  } catch (e) { toast(e.message, "error"); }
};

$("#collection-delete").onclick = async () => {
  const c = collections.find((x) => x.id === currentCollectionId);
  if (!c) return;
  if (!(await confirmDialog("Delete collection", `Delete "${c.name}"? Books stay on your shelf.`, "Delete"))) return;
  try {
    await api(`/api/collections/${c.id}`, { method: "DELETE" });
    loadCollections();
    show("library");
  } catch (e) { toast(e.message, "error"); }
};

let colShareId = null;
let colShareName = "";
async function loadCollectionShares() {
  const box = $("#col-shares-list");
  if (!colShareId) { box.innerHTML = ""; return; }
  box.innerHTML = `<p class="result-sub">Loading…</p>`;
  try {
    const shares = await api(`/api/collections/${colShareId}/shares`);
    box.innerHTML = "";
    if (!shares.length) {
      box.innerHTML = `<p class="result-sub">Not shared with anyone yet.</p>`;
      return;
    }
    for (const s of shares) {
      const row = document.createElement("div");
      row.className = "admin-row";
      const info = document.createElement("div");
      info.className = "au-email";
      info.textContent = `${s.username} (${s.can_edit ? "Can edit" : "Read-only"})`;
      const rev = document.createElement("button");
      rev.type = "button";
      rev.className = "btn-danger";
      rev.textContent = "Revoke";
      rev.onclick = async () => {
        rev.disabled = true;
        try {
          await api(`/api/collections/${colShareId}/shares/${s.user_id}`, { method: "DELETE" });
          loadCollectionShares();
          toast("Collection share removed");
        } catch (err) { $("#col-share-error").textContent = err.message; rev.disabled = false; }
      };
      row.append(info, rev);
      box.append(row);
    }
  } catch (err) {
    box.innerHTML = `<p class="error-line">${esc(err.message)}</p>`;
  }
}

$("#collection-share").onclick = () => {
  const c = collections.find((x) => x.id === currentCollectionId);
  if (!c || !c.own) return;
  colShareId = c.id;
  colShareName = c.name;
  $("#col-share-title").textContent = `Share “${c.name}”`;
  $("#col-share-user").value = "";
  $("#col-share-can-edit").checked = false;
  $("#col-share-error").textContent = "";
  $("#collection-share-dialog").showModal();
  loadCollectionShares();
};
$("#col-share-close").onclick = () => $("#collection-share-dialog").close();
$("#col-share-form").onsubmit = async (e) => {
  e.preventDefault();
  if (!colShareId) return;
  $("#col-share-error").textContent = "";
  const btn = $("#col-share-submit");
  btn.disabled = true;
  try {
    await api(`/api/collections/${colShareId}/shares`, {
      method: "POST",
      json: { username: $("#col-share-user").value, can_edit: $("#col-share-can-edit").checked },
    });
    $("#col-share-user").value = "";
    loadCollectionShares();
    toast("Collection shared", "ok");
  } catch (err) {
    $("#col-share-error").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
};
$("#col-public-link-btn").onclick = () => {
  if (!colShareId) return;
  $("#collection-share-dialog").close();
  openPublicShareDialog("collection", colShareId, colShareName, false);
};

let collectBookId = null;
let collectBulkIds = null;

async function openBulkCollectionDialog(ids) {
  collectBookId = null;
  collectBulkIds = ids;
  $("#collection-error").textContent = "";
  try {
    const cols = await api("/api/collections?editable_only=1");
    const box = $("#collection-list");
    box.innerHTML = "";
    if (!cols.length) box.innerHTML = `<p class="result-sub">No editable collections yet — create one below.</p>`;
    for (const c of cols) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "kindle-device";
      btn.innerHTML = `<strong>${esc(c.name)}</strong><span class="result-sub">Add ${ids.length} book${ids.length === 1 ? "" : "s"}</span>`;
      btn.onclick = async () => {
        try {
          await api("/api/books/bulk", { method: "POST", json: { book_ids: ids, action: "collection_add", collection_id: c.id } });
          $("#collection-dialog").close();
          loadCollections();
          toast(`Added ${ids.length} book${ids.length === 1 ? "" : "s"} to ${c.name}`, "ok");
        } catch (e) { $("#collection-error").textContent = e.message; }
      };
      box.append(btn);
    }
    $("#collection-dialog").showModal();
  } catch (e) { toast(e.message, "error"); }
}

async function openCollectionDialog(b) {
  collectBulkIds = null;
  collectBookId = b.id;
  $("#collection-error").textContent = "";
  try {
    const cols = await api(`/api/collections?book_id=${b.id}&editable_only=1`);
    const box = $("#collection-list");
    box.innerHTML = "";
    if (!cols.length) box.innerHTML = `<p class="result-sub">No editable collections yet — create one below.</p>`;
    for (const c of cols) {
      const row = document.createElement("label");
      row.className = "check-row collection-row";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = !!c.member;
      cb.onchange = async () => {
        try {
          if (cb.checked) await api(`/api/collections/${c.id}/books`, { method: "POST", json: { book_id: b.id } });
          else await api(`/api/collections/${c.id}/books/${b.id}`, { method: "DELETE" });
          loadCollections();
          rerenderView();
        } catch (e) { cb.checked = !cb.checked; $("#collection-error").textContent = e.message; }
      };
      row.append(cb, document.createTextNode(` ${c.name} `));
      const n = document.createElement("span");
      n.className = "result-sub";
      n.textContent = c.book_count ? `(${c.book_count})` : "(empty)";
      row.append(n);
      box.append(row);
    }
    $("#collection-dialog").showModal();
  } catch (e) { toast(e.message, "error"); }
}

$("#collection-close").onclick = () => $("#collection-dialog").close();
$("#collection-create-form").onsubmit = async (e) => {
  e.preventDefault();
  const name = $("#collection-new-name").value.trim();
  if (!name) return;
  const btn = e.submitter || $("#collection-create-form [type=submit]");
  btn.disabled = true;
  try {
    const created = await api("/api/collections", { method: "POST", json: { name } });
    $("#collection-new-name").value = "";
    await loadCollections();
    if (collectBulkIds) {
      await api("/api/books/bulk", { method: "POST", json: { book_ids: collectBulkIds, action: "collection_add", collection_id: created.id } });
      $("#collection-dialog").close();
      toast(`Added ${collectBulkIds.length} book(s) to ${created.name}`, "ok");
    } else if (collectBookId) {
      openCollectionDialog({ id: collectBookId });
    }
  } catch (e) { $("#collection-error").textContent = e.message; }
  finally { btn.disabled = false; }
};

/* ---------- smart shelves ---------- */
let smartShelves = [];
let currentSmartShelfData = null;
let editingSmartShelfId = null;
let ssPreviewTimer = null;
let ssPreviewSeq = 0;

const SS_FIELDS = {
  status: {
    label: "Reading status",
    ops: [["eq", "is"], ["neq", "is not"]],
    kind: "select",
    options: [["unset", "Unset (no status)"], ["want", "Want to read"], ["reading", "Reading"], ["read", "Read"], ["dnf", "Did not finish"]],
  },
  rating: {
    label: "Rating (0–5)",
    ops: [["gte", "≥"], ["lte", "≤"], ["eq", "="], ["gt", ">"], ["lt", "<"]],
    kind: "number", min: 0, max: 5, step: 0.5, placeholder: "4",
  },
  ext: {
    label: "Format",
    ops: [["eq", "is"], ["in", "in list"]],
    kind: "text", placeholder: "epub (or epub, pdf)",
  },
  language: {
    label: "Language",
    ops: [["eq", "is"], ["contains", "contains"]],
    kind: "text", placeholder: "en",
  },
  authors: {
    label: "Author",
    ops: [["contains", "contains"]],
    kind: "text", placeholder: "Author name",
  },
  categories: {
    label: "Categories",
    ops: [["contains", "contains"]],
    kind: "text", placeholder: "Science Fiction",
  },
  series: {
    label: "Series",
    ops: [["contains", "contains"], ["is_set", "is set"], ["is_empty", "is empty"]],
    kind: "text", placeholder: "Series name",
  },
  year: {
    label: "Publication year",
    ops: [["gte", "≥"], ["lte", "≤"], ["eq", "="]],
    kind: "number", min: 1, max: 9999, step: 1, placeholder: "2020",
  },
  pct: {
    label: "Progress (%)",
    ops: [["gte", "≥"], ["lte", "≤"], ["eq", "="]],
    kind: "number", min: 0, max: 100, step: 1, placeholder: "50",
  },
  added_days: {
    label: "Added days ago",
    ops: [["lte", "within last N days"], ["gte", "more than N days ago"]],
    kind: "number", min: 0, max: 36500, step: 1, placeholder: "30",
  },
  tags: {
    label: "Tags",
    ops: [["contains", "contains"]],
    kind: "text", placeholder: "tag",
  },
};

const SS_PRESETS = {
  "unread-epub": {
    name: "Unread EPUBs",
    match: "all",
    sort_by: "recent",
    rules: [{ field: "ext", op: "eq", value: "epub" }, { field: "status", op: "eq", value: "unset" }],
  },
  "top-rated": {
    name: "Top Rated 4★+",
    match: "all",
    sort_by: "rating",
    rules: [{ field: "rating", op: "gte", value: 4 }],
  },
  "recent-30": {
    name: "Added Last 30 Days",
    match: "all",
    sort_by: "recent",
    rules: [{ field: "added_days", op: "lte", value: 30 }],
  },
  "in-progress": {
    name: "In Progress",
    match: "all",
    sort_by: "progress",
    rules: [{ field: "status", op: "eq", value: "reading" }],
  },
};

async function loadSmartShelves() {
  try { smartShelves = await api("/api/smart-shelves"); }
  catch { return; }
  const box = $("#side-smart-shelves");
  box.innerHTML = "";
  for (const s of smartShelves) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "side-link";
    btn.dataset.view = "smart_shelf";
    btn.dataset.ssid = s.id;
    btn.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3l2.3 5.7L20 11l-5.7 2.3L12 19l-2.3-5.7L4 11l5.7-2.3z"/></svg>${esc(s.name)}`;
    btn.onclick = () => show("smart_shelf", s.id);
    box.append(btn);
  }
  updateSidebarActive();
}

async function loadSmartShelf() {
  try {
    const s = await api(`/api/smart-shelves/${currentSmartShelfId}/books`);
    currentSmartShelfData = s;
    const books = s.books.slice();
    $("#library-title").textContent = s.name;
    $("#library-count").textContent = books.length ? `${books.length} item${books.length > 1 ? "s" : ""}` : "";
    $("#shelf-empty").innerHTML = `No books match these rules.<small>Click "Edit Rules" to adjust the criteria.</small>`;
    $("#shelf-empty").hidden = !!books.length;
    fillTiles($("#grid"), books);
  } catch {
    show("library");
  }
}

function buildRuleRow(initial = { field: "status", op: "eq", value: "unset" }) {
  const row = document.createElement("div");
  row.className = "ss-rule-row";

  const fieldSel = document.createElement("select");
  fieldSel.className = "ss-rule-field";
  fieldSel.setAttribute("aria-label", "Rule field");
  for (const [k, def] of Object.entries(SS_FIELDS)) {
    const o = document.createElement("option");
    o.value = k;
    o.textContent = def.label;
    fieldSel.append(o);
  }
  fieldSel.value = SS_FIELDS[initial.field] ? initial.field : "status";

  const opSel = document.createElement("select");
  opSel.className = "ss-rule-op";
  opSel.setAttribute("aria-label", "Rule operator");

  let valEl = null;

  const rmBtn = document.createElement("button");
  rmBtn.type = "button";
  rmBtn.className = "btn-ghost ss-rule-rm";
  rmBtn.setAttribute("aria-label", "Remove rule");
  rmBtn.textContent = "✕";
  rmBtn.onclick = () => { row.remove(); scheduleSmartPreview(); };

  function syncValVisibility() {
    if (!valEl) return;
    const hideVal = fieldSel.value === "series" && (opSel.value === "is_set" || opSel.value === "is_empty");
    valEl.hidden = hideVal;
  }

  function rebuildOpsAndVal(initOp = null, initVal = null) {
    const def = SS_FIELDS[fieldSel.value];
    opSel.innerHTML = "";
    for (const [ok, ol] of def.ops) {
      const o = document.createElement("option");
      o.value = ok;
      o.textContent = ol;
      opSel.append(o);
    }
    if (initOp && def.ops.some(([k]) => k === initOp)) opSel.value = initOp;

    if (valEl) valEl.remove();
    if (def.kind === "select") {
      valEl = document.createElement("select");
      for (const [vk, vl] of def.options) {
        const o = document.createElement("option");
        o.value = vk;
        o.textContent = vl;
        valEl.append(o);
      }
      if (initVal != null && def.options.some(([k]) => k === String(initVal))) {
        valEl.value = String(initVal);
      }
    } else {
      valEl = document.createElement("input");
      valEl.type = def.kind === "number" ? "number" : "text";
      if (def.min != null) valEl.min = String(def.min);
      if (def.max != null) valEl.max = String(def.max);
      if (def.step != null) valEl.step = String(def.step);
      valEl.placeholder = def.placeholder || "";
      if (initVal != null) {
        valEl.value = Array.isArray(initVal) ? initVal.join(", ") : String(initVal);
      }
    }
    valEl.className = "ss-rule-val";
    valEl.setAttribute("aria-label", "Rule value");
    valEl.addEventListener("input", scheduleSmartPreview);
    valEl.addEventListener("change", scheduleSmartPreview);
    row.insertBefore(valEl, rmBtn);
    syncValVisibility();
  }

  fieldSel.onchange = () => { rebuildOpsAndVal(); scheduleSmartPreview(); };
  opSel.onchange = () => { syncValVisibility(); scheduleSmartPreview(); };

  row.append(fieldSel, opSel, rmBtn);
  rebuildOpsAndVal(initial.op, initial.value);
  return row;
}

function collectSmartRules(strict = false) {
  const rules = [];
  for (const row of document.querySelectorAll("#ss-rules .ss-rule-row")) {
    const field = row.querySelector(".ss-rule-field").value;
    const op = row.querySelector(".ss-rule-op").value;
    const valEl = row.querySelector(".ss-rule-val");
    const def = SS_FIELDS[field];
    if (field === "series" && (op === "is_set" || op === "is_empty")) {
      rules.push({ field, op });
      continue;
    }
    const raw = (valEl?.value ?? "").trim();
    if (!raw) {
      if (strict) throw new Error(`Please enter a value for ${def.label}.`);
      continue;
    }
    if (def.kind === "number") {
      const num = Number(raw);
      if (!Number.isFinite(num)) {
        if (strict) throw new Error(`Invalid number for ${def.label}.`);
        continue;
      }
      rules.push({ field, op, value: num });
    } else if (field === "ext" && op === "in") {
      const list = raw.split(",").map((x) => x.trim().toLowerCase()).filter(Boolean);
      if (!list.length) {
        if (strict) throw new Error("Please enter at least one format.");
        continue;
      }
      rules.push({ field, op, value: list });
    } else {
      rules.push({ field, op, value: raw });
    }
  }
  return rules;
}

async function runSmartPreview() {
  const seq = ++ssPreviewSeq;
  const el = $("#ss-preview-count");
  let rules;
  try { rules = collectSmartRules(false); } catch { return; }
  try {
    const res = await api("/api/smart-shelves/preview", {
      method: "POST",
      json: { match: $("#ss-match").value, rules, sort_by: $("#ss-sort").value },
    });
    if (seq !== ssPreviewSeq) return;
    el.textContent = `${res.count} matching book${res.count === 1 ? "" : "s"}`;
  } catch (err) {
    if (seq === ssPreviewSeq) el.textContent = err.message;
  }
}

function scheduleSmartPreview() {
  clearTimeout(ssPreviewTimer);
  ssPreviewTimer = setTimeout(runSmartPreview, 180);
}

function openSmartShelfDialog(shelf = null) {
  editingSmartShelfId = shelf ? shelf.id : null;
  $("#ss-error").textContent = "";
  $("#ss-title").textContent = shelf ? "Edit Smart Shelf" : "New Smart Shelf";
  $("#ss-name").value = shelf ? shelf.name : "";
  const r = shelf?.rules || { match: "all", rules: [{ field: "status", op: "eq", value: "unset" }] };
  $("#ss-match").value = r.match === "any" ? "any" : "all";
  $("#ss-sort").value = shelf?.sort_by || "recent";
  $("#ss-delete").hidden = !shelf;
  const box = $("#ss-rules");
  box.innerHTML = "";
  const list = Array.isArray(r.rules) && r.rules.length ? r.rules : [];
  for (const rule of list) box.append(buildRuleRow(rule));
  $("#smart-shelf-dialog").showModal();
  runSmartPreview();
  $("#ss-name").focus();
}

async function deleteSmartShelfById(id) {
  const s = smartShelves.find((x) => x.id === id) || currentSmartShelfData;
  const label = s?.name || "this smart shelf";
  if (!(await confirmDialog("Delete smart shelf", `Delete "${label}"? Books stay on your shelf.`, "Delete"))) return false;
  try {
    await api(`/api/smart-shelves/${id}`, { method: "DELETE" });
    await loadSmartShelves();
    if (currentView === "smart_shelf" && currentSmartShelfId === id) show("library");
    toast("Smart shelf deleted");
    return true;
  } catch (e) {
    toast(e.message, "error");
    return false;
  }
}

$("#nav-new-smart-shelf").onclick = () => openSmartShelfDialog(null);
$("#ss-close").onclick = () => $("#smart-shelf-dialog").close();
$("#smart-shelf-dialog").addEventListener("click", (e) => {
  if (e.target === e.currentTarget) e.currentTarget.close();
});
$("#ss-add-rule").onclick = () => {
  $("#ss-rules").append(buildRuleRow({ field: "status", op: "eq", value: "unset" }));
  scheduleSmartPreview();
};
$("#ss-match").onchange = scheduleSmartPreview;
$("#ss-sort").onchange = scheduleSmartPreview;
document.querySelectorAll("#ss-presets [data-ss-preset]").forEach((btn) => {
  btn.onclick = () => {
    const preset = SS_PRESETS[btn.dataset.ssPreset];
    if (!preset) return;
    if (!editingSmartShelfId && !$("#ss-name").value.trim()) $("#ss-name").value = preset.name;
    $("#ss-match").value = preset.match;
    $("#ss-sort").value = preset.sort_by;
    const box = $("#ss-rules");
    box.innerHTML = "";
    for (const rule of preset.rules) box.append(buildRuleRow(rule));
    runSmartPreview();
  };
});
$("#smart-shelf-edit").onclick = () => {
  const s = (currentSmartShelfData && currentSmartShelfData.id === currentSmartShelfId)
    ? currentSmartShelfData
    : smartShelves.find((x) => x.id === currentSmartShelfId);
  if (s) openSmartShelfDialog(s);
};
$("#smart-shelf-delete").onclick = () => {
  if (currentSmartShelfId != null) deleteSmartShelfById(currentSmartShelfId);
};
$("#ss-delete").onclick = async () => {
  if (editingSmartShelfId != null && await deleteSmartShelfById(editingSmartShelfId)) {
    $("#smart-shelf-dialog").close();
  }
};
$("#ss-form").onsubmit = async (e) => {
  e.preventDefault();
  $("#ss-error").textContent = "";
  const name = $("#ss-name").value.trim();
  if (!name) { $("#ss-error").textContent = "Name is required."; return; }
  let rules;
  try { rules = collectSmartRules(true); }
  catch (err) { $("#ss-error").textContent = err.message; return; }
  const payload = {
    name,
    rules: { match: $("#ss-match").value, rules },
    sort_by: $("#ss-sort").value,
  };
  const btn = $("#ss-save");
  btn.disabled = true;
  try {
    const saved = editingSmartShelfId != null
      ? await api(`/api/smart-shelves/${editingSmartShelfId}`, { method: "PATCH", json: payload })
      : await api("/api/smart-shelves", { method: "POST", json: payload });
    await loadSmartShelves();
    $("#smart-shelf-dialog").close();
    show("smart_shelf", saved.id);
    toast(editingSmartShelfId != null ? "Smart shelf updated" : "Smart shelf created", "ok");
  } catch (err) {
    $("#ss-error").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
};

/* ---------- shelf book detail & metadata editor modal ---------- */
let sdBook = null;
$("#sd-close").onclick = () => $("#shelf-detail-dialog").close();
$("#shelf-detail-dialog").addEventListener("click", (e) => {
  if (e.target === e.currentTarget) e.currentTarget.close();
});

function renderSdStars(rating) {
  const row = $("#sd-stars");
  row.innerHTML = "";
  const val = Number(rating || 0);
  const setRating = async (nextVal) => {
    if (!sdBook) return;
    const next = sdBook.rating === nextVal ? null : nextVal;
    try {
      const out = await api(`/api/books/${sdBook.id}/meta`, { method: "PUT", json: { rating: next } });
      sdBook.rating = out.rating;
      renderSdStars(sdBook.rating);
      rerenderView();
    } catch (err) { $("#sd-error").textContent = err.message; }
  };
  for (let i = 1; i <= 5; i++) {
    const slot = document.createElement("span");
    const state = val >= i ? "full" : val >= i - 0.5 ? "half" : "empty";
    slot.className = `star-slot is-${state}`;
    slot.innerHTML = `<span class="star-vis" aria-hidden="true">${state === "empty" ? "☆" : '<span class="star-fill">★</span>'}${state === "half" ? '<span class="star-base">☆</span>' : ""}</span>`;
    const halfVal = i - 0.5;
    const bLeft = document.createElement("button");
    bLeft.type = "button";
    bLeft.className = "star-half star-half-l";
    bLeft.setAttribute("aria-label", `Rate ${halfVal} stars`);
    bLeft.title = `${halfVal} ★`;
    bLeft.onclick = () => setRating(halfVal);
    const bRight = document.createElement("button");
    bRight.type = "button";
    bRight.className = "star-half star-half-r";
    bRight.setAttribute("aria-label", `Rate ${i} star${i > 1 ? "s" : ""}`);
    bRight.title = `${i} ★`;
    bRight.onclick = () => setRating(i);
    slot.append(bLeft, bRight);
    row.append(slot);
  }
  const num = document.createElement("span");
  num.className = "star-val result-sub";
  num.textContent = val > 0 ? `${val}/5` : "";
  row.append(num);
  if (val > 0) {
    const clr = document.createElement("button");
    clr.type = "button";
    clr.className = "btn-ghost star-clear";
    clr.textContent = "✕";
    clr.title = "Clear rating";
    clr.setAttribute("aria-label", "Clear rating");
    clr.onclick = () => setRating(null);
    row.append(clr);
  }
}

async function loadSdShares(bookId) {
  const box = $("#sd-shares-list");
  box.innerHTML = "";
  try {
    const rows = await api(`/api/books/${bookId}/shares`);
    if (!rows.length) { box.textContent = "Not shared with anyone yet."; return; }
    for (const s of rows) {
      const r = document.createElement("div");
      r.className = "admin-row";
      const nm = document.createElement("span");
      nm.textContent = s.username;
      const rev = document.createElement("button");
      rev.type = "button"; rev.className = "btn-ghost"; rev.textContent = "Revoke";
      rev.onclick = async () => {
        try {
          await api(`/api/books/${bookId}/shares/${s.user_id}`, { method: "DELETE" });
          loadSdShares(bookId);
          toast(`Revoked access for ${s.username}`);
        } catch (err) { $("#sd-error").textContent = err.message; }
      };
      r.append(nm, rev);
      box.append(r);
    }
  } catch { box.textContent = ""; }
}

function parseLockedFields(b) {
  if (Array.isArray(b?.locked_fields_list)) return [...b.locked_fields_list];
  try {
    const parsed = JSON.parse(b?.locked_fields || "[]");
    return Array.isArray(parsed) ? parsed : [];
  } catch { return []; }
}

function renderSdLocks(locked) {
  const set = new Set(locked || []);
  document.querySelectorAll("#shelf-detail-dialog [data-lock-field]").forEach((btn) => {
    const f = btn.dataset.lockField;
    const isLocked = set.has(f);
    btn.classList.toggle("locked", isLocked);
    btn.setAttribute("aria-pressed", isLocked ? "true" : "false");
    btn.textContent = f === "cover" ? (isLocked ? "🔒 Cover" : "🔓 Cover") : (isLocked ? "🔒" : "🔓");
  });
}

document.querySelectorAll("#shelf-detail-dialog [data-lock-field]").forEach((btn) => {
  btn.onclick = async () => {
    if (!sdBook) return;
    const field = btn.dataset.lockField;
    const current = new Set(parseLockedFields(sdBook));
    if (current.has(field)) current.delete(field);
    else current.add(field);
    const next = [...current];
    btn.disabled = true;
    try {
      const out = await api(`/api/books/${sdBook.id}/locks`, {
        method: "PUT",
        json: { locked_fields: next },
      });
      sdBook.locked_fields_list = out.locked_fields || [];
      sdBook.locked_fields = JSON.stringify(sdBook.locked_fields_list);
      renderSdLocks(sdBook.locked_fields_list);
    } catch (err) {
      $("#sd-error").textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  };
});

function renderSdFormats(b) {
  const box = $("#sd-formats-list");
  if (!box) return;
  box.innerHTML = "";
  const alts = Array.isArray(b.alt_formats) ? b.alt_formats : [];
  const curPill = document.createElement("span");
  curPill.className = "badge sd-fmt-current";
  curPill.textContent = `${(b.ext || "").toUpperCase()}${b.size ? ` · ${fmtBytes(b.size)}` : ""} (current)`;
  box.append(curPill);
  for (const f of alts) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-ghost sd-fmt-btn";
    btn.textContent = `${(f.ext || "").toUpperCase()}${f.size ? ` · ${fmtBytes(f.size)}` : ""}`;
    btn.title = "Open linked edition";
    btn.onclick = () => openShelfDetail({ id: f.id });
    box.append(btn);
    const readBtn = document.createElement("button");
    readBtn.type = "button";
    readBtn.className = "btn-ghost sd-fmt-read";
    readBtn.textContent = `Read ${(f.ext || "").toUpperCase()}`;
    readBtn.onclick = () => openReader(f.id);
    box.append(readBtn);
  }
  const canEdit = b.added_by === me_id || me_role === "admin";
  const groupBtn = $("#sd-group-btn");
  if (groupBtn) groupBtn.hidden = !canEdit;
  const ungroupBtn = $("#sd-ungroup-btn");
  if (ungroupBtn) ungroupBtn.hidden = !canEdit || !(alts.length > 0 || b.work_group_id);
}

async function loadSdReads(bookId) {
  const box = $("#sd-rereads-list");
  if (!box) return;
  box.innerHTML = "";
  try {
    const rows = await api(`/api/books/${bookId}/reads`);
    if (!rows.length) {
      box.innerHTML = `<span class="result-sub">No logged reads yet.</span>`;
      return;
    }
    for (const r of rows) {
      const row = document.createElement("div");
      row.className = "sd-reread-row";
      const bits = [
        r.started_at || r.finished_at ? `${r.started_at || "?"} → ${r.finished_at || "?"}` : (r.created_at || "").slice(0, 10),
        r.rating != null ? `${r.rating} ★` : "",
        r.notes || "",
      ].filter(Boolean);
      const txt = document.createElement("span");
      txt.textContent = bits.join(" · ");
      const del = document.createElement("button");
      del.type = "button";
      del.className = "btn-ghost";
      del.textContent = "Remove";
      del.onclick = async () => {
        try {
          await api(`/api/books/${bookId}/reads/${r.id}`, { method: "DELETE" });
          await openShelfDetail({ id: bookId });
        } catch (err) { $("#sd-error").textContent = err.message; }
      };
      row.append(txt, del);
      box.append(row);
    }
  } catch { box.textContent = ""; }
}

function populateSd(b) {
  sdBook = b;
  $("#sd-error").textContent = "";
  $("#sd-title").textContent = b.title || "Untitled";
  const sdAuthors = $("#sd-authors");
  sdAuthors.innerHTML = "";
  const authorTokens = (b.authors || "").split(",").map((s) => s.trim()).filter(Boolean);
  authorTokens.forEach((name, idx) => {
    if (idx > 0) sdAuthors.append(document.createTextNode(", "));
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "author-link";
    btn.textContent = name;
    btn.onclick = () => {
      $("#shelf-detail-dialog").close();
      openAuthorHub(name);
    };
    sdAuthors.append(btn);
  });
  const bits = [(b.ext || "").toUpperCase(), b.size ? fmtBytes(b.size) : "", b.isbn ? `ISBN ${b.isbn}` : "", b.language || ""].filter(Boolean);
  $("#sd-facts").textContent = bits.join(" · ");
  const img = $("#sd-cover");
  img.src = b.cover_ext ? `/api/books/${b.id}/cover?v=${b.cover_v ?? 0}` : "";
  img.hidden = !b.cover_ext;
  $("#sd-cover-box").style.setProperty("--cover-c", b.cover_color || "var(--line)");
  $("#sd-status").value = b.status || "";
  renderSdStars(b.rating);
  $("#sd-desc-ro").textContent = b.description || "";
  renderSdFormats(b);
  $("#sd-group-picker").hidden = true;
  $("#sd-started-at").value = b.started_at || "";
  $("#sd-finished-at").value = b.finished_at || "";
  $("#sd-tags").value = b.tags || "";
  $("#sd-review").value = b.review || "";
  const rc = b.reread_count || 0;
  $("#sd-reread-count").textContent = rc ? `Re-reads: ${rc}` : "Reading log";
  $("#sd-reread-form").hidden = true;
  const canEdit = b.added_by === me_id || me_role === "admin";
  $("#sd-edit-sec").hidden = !canEdit;
  if (canEdit) {
    $("#sd-in-title").value = b.title || "";
    $("#sd-in-authors").value = b.authors || "";
    $("#sd-in-series").value = b.series || "";
    $("#sd-in-series-index").value = b.series_index ?? "";
    $("#sd-in-categories").value = b.categories || "";
    $("#sd-in-year").value = b.year ?? "";
    $("#sd-in-language").value = b.language || "";
    $("#sd-in-isbn").value = b.isbn || "";
    $("#sd-in-desc").value = b.description || "";
    renderSdLocks(parseLockedFields(b));
  }
  const bcBtn = $("#sd-broadcast");
  if (bcBtn) bcBtn.hidden = me_role !== "admin";
  const canShare = !!b.own;
  if ($("#sd-replace-wrap")) $("#sd-replace-wrap").hidden = !canShare;
  $("#sd-shares-sec").hidden = !canShare;
  if (canShare) loadSdShares(b.id);
}

let sdSeq = 0;
async function openShelfDetail(b) {
  const seq = ++sdSeq;
  populateSd(b);
  const dlg = $("#shelf-detail-dialog");
  if (!dlg.open) dlg.showModal();
  try {
    const fresh = await api(`/api/books/${b.id}`);
    if (seq !== sdSeq || !$("#shelf-detail-dialog").open) return;
    populateSd(fresh);
    loadSdReads(b.id);
  } catch {}
}

$("#sd-read").onclick = () => { if (sdBook) openReader(sdBook.id); };
$("#sd-broadcast")?.addEventListener("click", () => { if (sdBook) openBroadcastDialog(sdBook); });
$("#sd-status").onchange = async (e) => {
  if (!sdBook) return;
  try {
    const out = await api(`/api/books/${sdBook.id}/meta`, { method: "PUT", json: { status: e.target.value || null } });
    sdBook.status = out.status;
    await openShelfDetail(sdBook);
    rerenderView();
  } catch (err) { $("#sd-error").textContent = err.message; }
};
$("#sd-journal-form").onsubmit = async (e) => {
  e.preventDefault();
  if (!sdBook) return;
  $("#sd-error").textContent = "";
  try {
    const out = await api(`/api/books/${sdBook.id}/meta`, {
      method: "PUT",
      json: {
        started_at: $("#sd-started-at").value || "",
        finished_at: $("#sd-finished-at").value || "",
        tags: $("#sd-tags").value,
        review: $("#sd-review").value,
      },
    });
    sdBook.started_at = out.started_at;
    sdBook.finished_at = out.finished_at;
    sdBook.tags = out.tags;
    sdBook.review = out.review;
    $("#sd-tags").value = out.tags || "";
    rerenderView();
    toast("Journal saved", "ok");
  } catch (err) { $("#sd-error").textContent = err.message; }
};
$("#sd-reread-add").onclick = () => {
  const f = $("#sd-reread-form");
  f.hidden = !f.hidden;
};
$("#sd-reread-cancel").onclick = () => {
  $("#sd-reread-form").hidden = true;
};
$("#sd-reread-form").onsubmit = async (e) => {
  e.preventDefault();
  if (!sdBook) return;
  $("#sd-error").textContent = "";
  const rRaw = $("#sd-reread-rating").value.trim();
  const payload = {
    started_at: $("#sd-reread-started").value || null,
    finished_at: $("#sd-reread-finished").value || null,
    rating: rRaw === "" ? null : Number(rRaw),
    notes: $("#sd-reread-notes").value.trim(),
  };
  try {
    await api(`/api/books/${sdBook.id}/reads`, { method: "POST", json: payload });
    $("#sd-reread-form").reset();
    $("#sd-reread-form").hidden = true;
    await openShelfDetail(sdBook);
    toast("Reading log entry added", "ok");
  } catch (err) { $("#sd-error").textContent = err.message; }
};
$("#sd-group-btn").onclick = async () => {
  if (!sdBook) return;
  const picker = $("#sd-group-picker");
  if (!picker.hidden) { picker.hidden = true; return; }
  try {
    const all = await api("/api/books");
    const linked = new Set((sdBook.alt_formats || []).map((f) => f.id));
    linked.add(sdBook.id);
    const sel = $("#sd-group-select");
    sel.innerHTML = "";
    const choices = all.filter((x) => !linked.has(x.id) && (x.added_by === me_id || me_role === "admin"));
    if (!choices.length) { toast("No other books available to link"); return; }
    for (const c of choices) {
      const opt = document.createElement("option");
      opt.value = String(c.id);
      opt.textContent = `${c.title} (${(c.ext || "").toUpperCase()})`;
      sel.append(opt);
    }
    picker.hidden = false;
  } catch (err) { $("#sd-error").textContent = err.message; }
};
$("#sd-group-cancel").onclick = () => { $("#sd-group-picker").hidden = true; };
$("#sd-group-confirm").onclick = async () => {
  if (!sdBook) return;
  const otherId = Number($("#sd-group-select").value);
  if (!otherId) return;
  try {
    await api(`/api/books/${sdBook.id}/group`, { method: "POST", json: { other_book_id: otherId } });
    $("#sd-group-picker").hidden = true;
    await openShelfDetail(sdBook);
    rerenderView();
    toast("Formats linked", "ok");
  } catch (err) { $("#sd-error").textContent = err.message; }
};
$("#sd-ungroup-btn").onclick = async () => {
  if (!sdBook) return;
  try {
    await api(`/api/books/${sdBook.id}/group`, { method: "DELETE" });
    await openShelfDetail(sdBook);
    rerenderView();
    toast("Format unlinked");
  } catch (err) { $("#sd-error").textContent = err.message; }
};
function copySdUserFields(dst, src) {
  for (const k of [
    "own", "shared_by", "status", "rating", "started_at", "finished_at",
    "tags", "review", "reread_count", "alt_formats", "work_group_id",
  ]) dst[k] = src[k];
  if (dst.cover_v === undefined) dst.cover_v = src.cover_v;
  return dst;
}

$("#sd-form").onsubmit = async (e) => {
  e.preventDefault();
  if (!sdBook) return;
  $("#sd-error").textContent = "";
  const idxVal = $("#sd-in-series-index").value.trim();
  const yrVal = $("#sd-in-year").value.trim();
  const payload = {
    title: $("#sd-in-title").value.trim() || sdBook.title,
    authors: $("#sd-in-authors").value.trim(),
    series: $("#sd-in-series").value.trim(),
    series_index: idxVal === "" ? null : Number(idxVal),
    categories: $("#sd-in-categories").value.trim(),
    year: yrVal === "" ? null : parseInt(yrVal, 10),
    language: $("#sd-in-language").value.trim(),
    isbn: $("#sd-in-isbn").value.trim(),
    description: $("#sd-in-desc").value.trim(),
  };
  try {
    const updated = await api(`/api/books/${sdBook.id}`, { method: "PATCH", json: payload });
    copySdUserFields(updated, sdBook);
    populateSd(updated);
    rerenderView();
    toast("Metadata saved", "ok");
  } catch (err) { $("#sd-error").textContent = err.message; }
};
$("#sd-remeta").onclick = async () => {
  if (!sdBook) return;
  $("#sd-remeta").disabled = true;
  try {
    await api(`/api/books/${sdBook.id}/remetadata`, { method: "POST", json: { query: $("#sd-in-title").value.trim() } });
    await openShelfDetail(sdBook);
    rerenderView();
    toast("Metadata refreshed", "ok");
  } catch (err) { $("#sd-error").textContent = err.message; }
  finally { $("#sd-remeta").disabled = false; }
};
$("#sd-recover").onclick = async () => {
  if (!sdBook) return;
  $("#sd-recover").disabled = true;
  try {
    const res = await api(`/api/books/${sdBook.id}/cover`, { method: "POST" });
    sdBook.cover_v = (sdBook.cover_v || 0) + 1;
    await openShelfDetail(sdBook);
    rerenderView();
    toast(res.locked ? "Cover is locked (unlock to re-fetch)" : (res.updated ? "Cover updated" : "No better cover found"));
  } catch (err) { $("#sd-error").textContent = err.message; }
  finally { $("#sd-recover").disabled = false; }
};
$("#sd-export-obsidian")?.addEventListener("click", () => {
  if (!sdBook) return;
  window.open(`/api/annotations/export.md?book_id=${encodeURIComponent(sdBook.id)}&format=obsidian`, "_blank", "noopener,noreferrer");
});

/* ---------- metadata match dialog ---------- */
const MM_SOURCE_LABELS = {
  hardcover: "Hardcover",
  google: "Google Books",
  openlibrary: "Open Library",
};
const MM_FIELD_LABELS = [
  ["title", "Title"],
  ["authors", "Authors"],
  ["series", "Series"],
  ["series_index", "Series #"],
  ["categories", "Categories"],
  ["year", "Year"],
  ["language", "Language"],
  ["isbn", "ISBN"],
  ["description", "Description"],
];
let mmBook = null;
let mmCandidates = [];
let mmSelectedIdx = -1;

$("#mm-close").onclick = () => $("#meta-match-dialog").close();
$("#meta-match-dialog").addEventListener("click", (e) => {
  if (e.target === e.currentTarget) e.currentTarget.close();
});

function renderMmFields(cand) {
  const wrap = $("#mm-fields-wrap");
  const box = $("#mm-fields");
  box.innerHTML = "";
  if (!cand) {
    wrap.hidden = true;
    $("#mm-apply").disabled = true;
    return;
  }
  const locked = new Set(parseLockedFields(mmBook));
  let count = 0;
  for (const [key, label] of MM_FIELD_LABELS) {
    const val = cand[key];
    if (val === null || val === undefined || val === "") continue;
    count++;
    const row = document.createElement("label");
    row.className = "mm-field-row";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.dataset.mmField = key;
    cb.checked = !locked.has(key);
    const titleSpan = document.createElement("span");
    titleSpan.className = "mm-field-key";
    titleSpan.textContent = label + (locked.has(key) ? " (locked)" : "");
    const valSpan = document.createElement("span");
    valSpan.className = "mm-field-val";
    valSpan.textContent = String(val);
    row.append(cb, titleSpan, valSpan);
    box.appendChild(row);
  }
  const coverSrc = safeHttpUrl(cand.cover_url);
  if (coverSrc) {
    count++;
    const row = document.createElement("label");
    row.className = "mm-field-row";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.dataset.mmField = "cover";
    cb.checked = !locked.has("cover");
    const titleSpan = document.createElement("span");
    titleSpan.className = "mm-field-key";
    titleSpan.textContent = "Cover" + (locked.has("cover") ? " (locked)" : "");
    const valSpan = document.createElement("span");
    valSpan.className = "mm-field-val";
    valSpan.textContent = "Update cover artwork from match";
    row.append(cb, titleSpan, valSpan);
    box.appendChild(row);
  }
  wrap.hidden = count === 0;
  $("#mm-apply").disabled = count === 0;
}

function renderMmResults() {
  const box = $("#mm-results");
  box.innerHTML = "";
  if (!mmCandidates.length) {
    renderMmFields(null);
    return;
  }
  mmCandidates.forEach((cand, idx) => {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "mm-card" + (idx === mmSelectedIdx ? " active" : "");
    const cov = document.createElement("div");
    cov.className = "mm-cov";
    const coverSrc = safeHttpUrl(cand.cover_url);
    if (coverSrc) {
      const img = document.createElement("img");
      img.referrerPolicy = "no-referrer";
      img.src = coverSrc;
      img.alt = "";
      img.loading = "lazy";
      img.addEventListener("error", () => { img.hidden = true; });
      cov.appendChild(img);
    }
    const body = document.createElement("div");
    body.className = "mm-card-body";
    const top = document.createElement("div");
    top.className = "mm-card-top";
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = MM_SOURCE_LABELS[cand.source] || cand.source || "Match";
    const ttl = document.createElement("strong");
    ttl.className = "mm-card-title";
    ttl.textContent = cand.title || "Untitled";
    top.append(ttl, badge);

    const sub = document.createElement("div");
    sub.className = "result-sub";
    const bits = [cand.authors, cand.year, cand.series ? `${cand.series}${cand.series_index != null ? ` #${cand.series_index}` : ""}` : ""].filter(Boolean);
    sub.textContent = bits.join(" · ");

    body.append(top, sub);
    if (cand.description) {
      const desc = document.createElement("div");
      desc.className = "mm-card-desc";
      desc.textContent = cand.description.slice(0, 180) + (cand.description.length > 180 ? "…" : "");
      body.appendChild(desc);
    }
    card.append(cov, body);
    card.onclick = () => {
      mmSelectedIdx = idx;
      renderMmResults();
      renderMmFields(cand);
    };
    box.appendChild(card);
  });
}

async function runMetaMatchSearch() {
  if (!mmBook) return;
  const q = $("#mm-query").value.trim();
  $("#mm-search").disabled = true;
  $("#mm-status").textContent = "Searching Hardcover, Google Books & Open Library…";
  $("#mm-results").innerHTML = "";
  renderMmFields(null);
  try {
    const qs = q ? `?q=${encodeURIComponent(q)}` : "";
    const out = await api(`/api/books/${mmBook.id}/metadata/candidates${qs}`);
    mmCandidates = out.candidates || [];
    mmSelectedIdx = mmCandidates.length ? 0 : -1;
    $("#mm-status").textContent = mmCandidates.length
      ? `${mmCandidates.length} match${mmCandidates.length === 1 ? "" : "es"} found — select one to choose fields`
      : "No matches found. Try adjusting the title or author query.";
    renderMmResults();
    if (mmSelectedIdx >= 0) renderMmFields(mmCandidates[mmSelectedIdx]);
  } catch (err) {
    $("#mm-status").textContent = `Search failed: ${err.message}`;
  } finally {
    $("#mm-search").disabled = false;
  }
}

$("#sd-match-meta").onclick = () => {
  if (!sdBook) return;
  mmBook = sdBook;
  mmCandidates = [];
  mmSelectedIdx = -1;
  $("#mm-query").value = [sdBook.title !== "Unknown title" ? sdBook.title : "", sdBook.authors || ""].filter(Boolean).join(" ").trim();
  $("#meta-match-dialog").showModal();
  runMetaMatchSearch();
};

$("#mm-search-form").onsubmit = (e) => {
  e.preventDefault();
  runMetaMatchSearch();
};

$("#mm-apply").onclick = async () => {
  if (!mmBook || mmSelectedIdx < 0) return;
  const cand = mmCandidates[mmSelectedIdx];
  const fields = {};
  let coverUrl = null;
  document.querySelectorAll("#mm-fields input[type=checkbox]:checked").forEach((cb) => {
    const k = cb.dataset.mmField;
    if (k === "cover") coverUrl = cand.cover_url || null;
    else if (cand[k] !== undefined && cand[k] !== null && cand[k] !== "") fields[k] = cand[k];
  });
  if (!Object.keys(fields).length && !coverUrl) {
    $("#mm-status").textContent = "Select at least one field to apply.";
    return;
  }
  $("#mm-apply").disabled = true;
  try {
    const updated = await api(`/api/books/${mmBook.id}/metadata/apply`, {
      method: "POST",
      json: { fields, cover_url: coverUrl, lock_applied: $("#mm-lock").checked },
    });
    if (sdBook && sdBook.id === mmBook.id) {
      copySdUserFields(updated, sdBook);
      populateSd(updated);
    }
    rerenderView();
    $("#meta-match-dialog").close();
    toast("Metadata applied", "ok");
  } catch (err) {
    $("#mm-status").textContent = `Apply failed: ${err.message}`;
  } finally {
    $("#mm-apply").disabled = false;
  }
};
$("#sd-cover-file").onchange = async (e) => {
  const f = e.target.files[0];
  e.target.value = "";
  if (!f || !sdBook) return;
  const fd = new FormData();
  fd.append("file", f);
  try {
    const r = await fetch(`/api/books/${sdBook.id}/cover`, {
      method: "PUT", credentials: "same-origin", headers: { "X-Requested-With": "fetch" }, body: fd,
    });
    const out = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(out.detail || r.statusText);
    sdBook.cover_v = out.cover_v || ((sdBook.cover_v || 0) + 1);
    sdBook.cover_ext = out.cover_ext;
    await openShelfDetail(sdBook);
    rerenderView();
    toast("Cover uploaded", "ok");
  } catch (err) { $("#sd-error").textContent = err.message; }
};
let sdReplacing = false;
$("#sd-replace-file")?.addEventListener("change", async (e) => {
  const input = e.target;
  const f = input.files[0];
  input.value = "";
  if (!f || !sdBook || sdReplacing) return;
  const targetBookId = sdBook.id;
  const wrap = $("#sd-replace-wrap");
  const labelNode = wrap?.firstChild;
  const origLabel = "Replace file";
  sdReplacing = true;
  input.disabled = true;
  wrap?.setAttribute("aria-busy", "true");
  if (labelNode) labelNode.nodeValue = "Replacing… ";
  $("#sd-error").textContent = "";
  const fd = new FormData();
  fd.append("file", f);
  try {
    const out = await xhr("POST", `/api/books/${targetBookId}/replace`, {
      body: fd,
      uploadProgress: (done, total) => {
        if (labelNode && total > 0) labelNode.nodeValue = `Replacing ${Math.round((done / total) * 100)}% `;
      },
    });
    toast(
      out.replaced_book_id
        ? "Book file replaced (previous copy moved to Trash)"
        : "Identical file already on shelf",
      "ok",
    );
    if ($("#shelf-detail-dialog").open && sdBook?.id === targetBookId) {
      await openShelfDetail(out.book);
    }
    rerenderView();
  } catch (err) {
    if ($("#shelf-detail-dialog").open && sdBook?.id === targetBookId) {
      $("#sd-error").textContent = err.message;
    } else {
      toast(err.message, "error");
    }
  } finally {
    sdReplacing = false;
    input.disabled = false;
    wrap?.removeAttribute("aria-busy");
    if (labelNode) labelNode.nodeValue = origLabel;
  }
});
$("#sd-share-add").onclick = () => { if (sdBook) shareBook(sdBook); };

/* rows carry `source` from the pluggable registry ("zlibrary" | "libgen").
   Quota lines are z-lib only — LibGen has no account or daily quota. */
const SOURCES = {
  all: { search: "/api/sources/search", label: "All sources" },
  zlib: { search: "/api/sources/zlibrary/search", queue: "/api/sources/zlibrary/queue", label: "Z-Library", badge: "z-lib" },
  libgen: { search: "/api/sources/libgen/search", queue: "/api/sources/libgen/queue", label: "LibGen", badge: "LibGen" },
};
let findSource = "all";
function applySourceUI(s) {
  $("#src-all").classList.toggle("active", s === "all");
  $("#src-zlib").classList.toggle("active", s === "zlib");
  $("#src-libgen").classList.toggle("active", s === "libgen");
  $("#zlib-search").placeholder = s === "libgen" ? "Search LibGen…"
    : s === "zlib" ? "Search Z-Library…" : "Search all book sources…";
}
function setSource(s, { search = true, persist = true } = {}) {
  if (findSource === s) return;
  findSource = s;
  if (persist) lsSet("findSource", s);  // survive reloads: the toggle used to reset
  applySourceUI(s);
  $("#zlib-error").textContent = "";
  $("#zlib-error").classList.remove("store-warn");
  resetStoreFeed({ clearQuery: false });
  if (search) {
    if (s === "zlib" || s === "all") showQuota();
    if ($("#zlib-search").value.trim()) zlibSearch($("#zlib-search").value);
  }
}
$("#src-all").onclick = () => setSource("all");
$("#src-zlib").onclick = () => setSource("zlib");
$("#src-libgen").onclick = () => setSource("libgen");
const _savedSrc = lsGet("findSource");
applySourceUI(findSource = (_savedSrc === "zlib" || _savedSrc === "libgen" || _savedSrc === "all") ? _savedSrc : "all");

/* ---------- book store ---------- */
function syncStoreHeaderHeight() {
  const hdr = $(".content > header");
  if (!hdr) return;
  const sticky = getComputedStyle(hdr).position === "sticky";
  const h = hdr.getBoundingClientRect().height;
  document.documentElement.style.setProperty("--header-h", sticky && h > 0 ? `${Math.floor(h)}px` : "0px");
  updateStoreScrollChrome();
}
function syncTopBtnLift() {
  const transfers = $("#transfers");
  if (!transfers || transfers.childElementCount === 0) {
    document.documentElement.style.setProperty("--top-btn-lift", "0px");
    return;
  }
  const h = transfers.getBoundingClientRect().height;
  document.documentElement.style.setProperty("--top-btn-lift", h > 0 ? `${Math.ceil(h) + 12}px` : "0px");
}
const _storeHeaderEl = $(".content > header");
if (_storeHeaderEl && typeof ResizeObserver !== "undefined") {
  new ResizeObserver(syncStoreHeaderHeight).observe(_storeHeaderEl);
}
const _transfersEl = $("#transfers");
if (_transfersEl && typeof MutationObserver !== "undefined") {
  new MutationObserver(syncTopBtnLift).observe(_transfersEl, { childList: true, subtree: true });
}
window.addEventListener("resize", () => {
  syncStoreHeaderHeight();
  syncTopBtnLift();
}, { passive: true });

function showStore() {
  if (!storeQuery.trim()) {
    $("#zlib-error").textContent = "";
    $("#zlib-error").classList.remove("store-warn");
  }
  renderSourceCards();
  refreshQueue();  // fresh shelf/download states before results paint
  showQuota();
  syncStoreHeaderHeight();
  syncTopBtnLift();
  updateStoreScrollChrome();
  requestAnimationFrame(maybeLoadNextStorePage);
}

function sourceCard(name, status, extra = "") {
  return `<div class="source-card">
    <h3>${esc(name)}</h3>
    <p class="source-status">${esc(status)}</p>
    ${extra}
  </div>`;
}

function renderSourceCards() {
  const s = me_sources, admin = me_role === "admin";
  const mirrors = Array.isArray(s.libgen_mirrors) ? s.libgen_mirrors : [];
  let primaryHost = "";
  if (mirrors.length) {
    try { primaryHost = new URL(mirrors[0]).host; } catch { primaryHost = mirrors[0]; }
  }
  const libgenExtra = mirrors.length > 1
    ? `${primaryHost} (+${mirrors.length - 1} fallback)`
    : primaryHost;
  $("#source-cards").innerHTML =
    (s.zlib
      ? sourceCard("Z-Library", `Connected${s.zlib_domain ? ` · ${s.zlib_domain}` : ""}`,
          `<p class="result-sub" id="store-zlib-quota">Checking daily quota…</p>`)
      : sourceCard("Z-Library", "Not configured",
          `<p class="result-sub">${admin
            ? "Add the shared account under Settings → App settings → Z-Library account."
            : "Ask the admin to add the shared Z-Library account."}</p>`))
    + (s.libgen
      ? sourceCard("LibGen", `Ready${libgenExtra ? ` · ${libgenExtra}` : ""}`,
          `<p class="result-sub">No account or daily quota required. Automatic mirror failover enabled.</p>`)
      : sourceCard("LibGen", "Disabled",
          `<p class="result-sub">${admin
            ? "Enable LibGen under Settings → App settings → LibGen."
            : "Ask the admin to enable LibGen."}</p>`));
  const bothEnabled = !!(s.zlib && s.libgen);
  $("#src-all").hidden = !bothEnabled;
  $("#src-zlib").hidden = !s.zlib;
  $("#src-libgen").hidden = !s.libgen;
  $("#store-toolbar").hidden = !s.zlib && !s.libgen;
  const stickyBar = $("#store-sticky-bar");
  if (stickyBar) stickyBar.hidden = !s.zlib && !s.libgen;
  if (!s.zlib && !s.libgen) {
    resetStoreFeed({ clearQuery: true });
    return;
  }
  const hasSearch = !!$("#zlib-search").value.trim();
  if (findSource === "all" && !bothEnabled) {
    setSource(s.zlib ? "zlib" : "libgen", { search: hasSearch, persist: false });
  } else if (findSource !== "all" && !s[findSource]) {
    setSource(bothEnabled ? "all" : (s.zlib ? "zlib" : "libgen"), { search: hasSearch, persist: false });
  }
}

async function showQuota() {
  if (!me_sources.zlib) return;
  const el = $("#store-zlib-quota");  // hoisted: the catch below clears it too
  try {
    const l = await api("/api/zlib/limits");
    if (el) el.textContent = quotaText(l);
  } catch { if (el) el.textContent = ""; /* unconfigured — surfaced on search */ }
}

const quotaText = (l) => (l.total_allowed != null
  ? `Daily quota: ${l.total_remaining ?? "?"} of ${l.total_allowed ?? "?"} downloads left across ${l.accounts.length} account${l.accounts.length === 1 ? "" : "s"}`
  : `Daily quota: ${l.daily_remaining ?? "?"} of ${l.daily_allowed ?? "?"} downloads left`);

let zlibTimer;
let zlibSearchSeq = 0;  // incremented only on new search / reset; never by loadRelated
let relatedSearchSeq = 0;
let storeQuery = "";
let storePage = 0;
let storeTotalPages = null;
let storeHasMore = false;
let storeLoading = false;
let storeLoadingPage = 0;
let storeSeenKeys = new Set();
let storeResultCount = 0;
let storeEmptyStreak = 0;
let storePausedEmpty = false;
let storePartialEnd = false;
let storePageError = null;
let storeRestoreFocus = null;  // "row" | "footer" | null
let queueMap = new Map();  // store id -> queue job (status + in_library), fed by refreshQueue
const QUEUE_CHIP = {
  queued: "Queued", waiting_quota: "Waiting for quota", downloading: "Downloading…",
  processing: "Processing…",
};
function storeStatus(job) {  // chip label for a queue/shelf state, null = none
  if (!job) return null;
  if (job.in_library) return "On shelf ✓";
  return QUEUE_CHIP[job.status] || null;
}
let storeExt = validateStoreExt(lsGet("storeExt") || "");
let storeLang = lsGet("storeLang") || "";
const storeLangSel = $("#store-lang");
if (storeLangSel) {
  storeLangSel.value = storeLang;
  storeLang = storeLangSel.value;
  storeLangSel.onchange = () => {
    storeLang = storeLangSel.value;
    lsSet("storeLang", storeLang);
    if ($("#zlib-search").value.trim()) zlibSearch($("#zlib-search").value);
  };
}
function renderStoreChips() {
  const wrap = $("#store-chips");
  if (!wrap) return;
  const existing = wrap.querySelectorAll(".chip");
  if (!existing.length) {
    for (const [key, label] of [["", "All formats"],
        ...STORE_EXTS.map((e) => [e, e.toUpperCase()])]) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "chip";
      chip.dataset.ext = key;
      chip.textContent = label;
      chip.onclick = () => setStoreExt(key);
      wrap.append(chip);
    }
  }
  let activeChip = null;
  wrap.querySelectorAll(".chip").forEach((chip) => {
    const active = chip.dataset.ext === storeExt;
    chip.classList.toggle("active", active);
    chip.setAttribute("aria-pressed", String(active));
    if (active) activeChip = chip;
  });
  if (!existing.length && activeChip && storeExt) {
    requestAnimationFrame(() => activeChip.scrollIntoView?.({ inline: "nearest", block: "nearest" }));
  }
}
function setStoreExt(ext) {
  const next = validateStoreExt(ext);
  if (storeExt === next) return;
  storeExt = next;
  lsSet("storeExt", storeExt);
  renderStoreChips();
  if ($("#zlib-search").value.trim()) zlibSearch($("#zlib-search").value);  // page 1
}
$("#zlib-search").oninput = (e) => {
  clearTimeout(zlibTimer);
  zlibTimer = setTimeout(() => zlibSearch(e.target.value), 400);
};

function makeStoreSkeletons(count = 3) {
  const frag = document.createDocumentFragment();
  for (let i = 0; i < count; i++) {
    const row = document.createElement("div");
    row.className = "result-row result-row-skeleton";
    row.setAttribute("aria-hidden", "true");
    row.innerHTML = `
      <span class="skeleton sk-rank"></span>
      <div class="skeleton sk-cover"></div>
      <div class="result-main">
        <div class="skeleton sk-line sk-title"></div>
        <div class="skeleton sk-line sk-author"></div>
        <div class="skeleton sk-line sk-sub"></div>
      </div>
      <div class="result-meta">
        <span class="skeleton sk-line sk-meta"></span>
        <span class="skeleton sk-line sk-meta"></span>
      </div>`;
    frag.append(row);
  }
  return frag;
}

function prefersReducedMotion() {
  return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

function scrollStoreToResultsTop() {
  const results = $("#zlib-results");
  if (!results) return;
  const headerH = $(".content > header")?.getBoundingClientRect().height || 0;
  const stickyBar = $("#store-sticky-bar");
  const barH = stickyBar && !stickyBar.hidden ? stickyBar.getBoundingClientRect().height : 0;
  const offset = headerH + barH;
  const rect = results.getBoundingClientRect();
  if (rect.top < offset - 2) {
    const targetTop = Math.max(0, window.scrollY + rect.top - offset);
    if (window.scrollY > targetTop) {
      window.scrollTo({ top: targetTop, behavior: prefersReducedMotion() ? "auto" : "smooth" });
    }
  }
}

function resetStoreFeed({ clearQuery = false } = {}) {
  clearTimeout(zlibTimer);
  zlibTimer = null;
  ++zlibSearchSeq;
  storePage = 0;
  storeTotalPages = null;
  storeHasMore = false;
  storeLoading = false;
  storeLoadingPage = 0;
  storeSeenKeys.clear();
  storeResultCount = 0;
  storeEmptyStreak = 0;
  storePausedEmpty = false;
  storePartialEnd = false;
  storePageError = null;
  storeRestoreFocus = null;
  if (clearQuery) storeQuery = "";
  const errEl = $("#zlib-error");
  if (errEl) {
    errEl.textContent = "";
    errEl.classList.remove("store-warn");
  }
  const box = $("#zlib-results");
  if (box) box.innerHTML = "";
  renderStoreStatus();
  renderStoreFooter();
  updateStoreScrollChrome();
}

function renderStoreStatus() {
  const el = $("#store-status");
  if (!el) return;
  el.textContent = formatStoreStatus({
    query: storeQuery,
    loading: storeLoading,
    loadingPage: storeLoadingPage,
    page: storePage,
    totalPages: storeTotalPages,
    resultCount: storeResultCount,
    hasMore: storeHasMore,
  });
}

function renderStoreFooter() {
  const footer = $("#store-feed-footer");
  if (!footer) return;
  footer.innerHTML = "";
  const boxHasSkeleton = !!$("#zlib-results .result-row-skeleton");
  if (storeLoading && storePage > 0 && !boxHasSkeleton) {
    footer.hidden = false;
    footer.append(makeStoreSkeletons(3));
    return;
  }
  if (storePageError) {
    footer.hidden = false;
    const notice = document.createElement("div");
    notice.className = "store-feed-notice is-error";
    notice.setAttribute("role", "alert");
    const msg = document.createElement("span");
    msg.textContent = storePage === 0 && storeResultCount === 0
      ? `Search failed: ${storePageError}`
      : `Could not load more results: ${storePageError}`;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-ghost";
    btn.textContent = "Retry";
    btn.onclick = () => {
      storePageError = null;
      storeRestoreFocus = "row";
      zlibSearch(storeQuery, storePage === 0 ? 1 : storePage + 1);
    };
    notice.append(msg, btn);
    footer.append(notice);
    if (storeRestoreFocus === "footer") {
      btn.focus({ preventScroll: true });
      storeRestoreFocus = null;
    }
    return;
  }
  if (storePartialEnd) {
    footer.hidden = false;
    const notice = document.createElement("div");
    notice.className = "store-feed-notice";
    notice.setAttribute("role", "status");
    const msg = document.createElement("span");
    msg.textContent = `Some sources failed on page ${storePage}; more results may be available.`;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-ghost";
    btn.textContent = "Retry page";
    btn.onclick = () => {
      storePartialEnd = false;
      storeRestoreFocus = "row";
      zlibSearch(storeQuery, storePage, { retrySamePage: true });
    };
    notice.append(msg, btn);
    footer.append(notice);
    if (storeRestoreFocus === "footer") {
      btn.focus({ preventScroll: true });
      storeRestoreFocus = null;
    }
    return;
  }
  if (storePausedEmpty && storeHasMore) {
    footer.hidden = false;
    const notice = document.createElement("div");
    notice.className = "store-feed-notice";
    notice.setAttribute("role", "status");
    const msg = document.createElement("span");
    msg.textContent = `No matches on the last ${STORE_MAX_EMPTY_SKIPS} pages for the current filter.`;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-ghost";
    btn.textContent = "Keep searching next page";
    btn.onclick = () => {
      storeEmptyStreak = 0;
      storePausedEmpty = false;
      storeRestoreFocus = "row";
      zlibSearch(storeQuery, storePage + 1);
    };
    notice.append(msg, btn);
    footer.append(notice);
    if (storeRestoreFocus === "footer") {
      btn.focus({ preventScroll: true });
      storeRestoreFocus = null;
    }
    return;
  }
  if (!storeHasMore && storeResultCount > 0) {
    footer.hidden = false;
    const end = document.createElement("div");
    end.className = "store-feed-end";
    end.setAttribute("role", "status");
    end.textContent = `End of results · ${storeResultCount} book${storeResultCount === 1 ? "" : "s"}`;
    footer.append(end);
    return;
  }
  footer.hidden = true;
}

async function zlibSearch(q, page = 1, { retrySamePage = false } = {}) {
  const errEl = $("#zlib-error");
  const box = $("#zlib-results");
  let seq;
  if (page === 1 && !retrySamePage) {
    clearTimeout(zlibTimer);
    zlibTimer = null;
    if (!q.trim()) { resetStoreFeed({ clearQuery: true }); return; }
    const savedFocus = storeRestoreFocus;
    resetStoreFeed();
    storeRestoreFocus = savedFocus;
    storeQuery = q;
    seq = zlibSearchSeq;
    storeLoading = true;
    storeLoadingPage = 1;
    box.innerHTML = "";
    box.append(makeStoreSkeletons(4));
    scrollStoreToResultsTop();
    renderStoreStatus();
    renderStoreFooter();
  } else {
    if (storeLoading || !storeQuery.trim() || (!storeHasMore && !retrySamePage)) return;
    seq = zlibSearchSeq;
    storeLoading = true;
    storeLoadingPage = page;
    storePageError = null;
    storePausedEmpty = false;
    storePartialEnd = false;
    renderStoreStatus();
    renderStoreFooter();
  }
  try {
    const url = `${SOURCES[findSource].search}?q=${encodeURIComponent(storeQuery)}&page=${page}`
      + (storeExt ? `&ext=${encodeURIComponent(storeExt)}` : "")
      + (storeLang ? `&lang=${encodeURIComponent(storeLang)}` : "");
    const { results, total_pages, has_more, errors } = await api(url);
    if (seq !== zlibSearchSeq) return;  // a newer search superseded this one
    storePage = page;
    storeTotalPages = normalizeTotalPages(total_pages);
    storeHasMore = !!has_more;
    storeLoading = false;
    storeLoadingPage = 0;
    const warnText = formatPartialErrors(errors, page, SOURCES);
    if (warnText) {
      errEl.textContent = warnText;
      errEl.classList.add("store-warn");
    } else if (errEl.classList.contains("store-warn")) {
      errEl.textContent = "";
      errEl.classList.remove("store-warn");
    }
    storePartialEnd = Boolean(warnText && !storeHasMore);
    const fresh = filterNewStoreRows(results, storeSeenKeys);
    if (fresh.length > 0) {
      box.querySelectorAll(".result-row-skeleton").forEach((el) => el.remove());
      storeEmptyStreak = 0;
      const frag = document.createDocumentFragment();
      let firstRow = null;
      fresh.forEach((r, i) => {
        const row = resultRow(r, storeResultCount + 1);
        storeResultCount += 1;
        row.classList.add("result-row-enter");
        row.style.setProperty("--enter-delay", `${Math.min(i, 6) * 20}ms`);
        if (!firstRow) firstRow = row;
        frag.append(row);
      });
      box.append(frag);
      if (storeRestoreFocus === "row" && firstRow) {
        firstRow.focus({ preventScroll: true });
        storeRestoreFocus = null;
      }
    } else {
      storeEmptyStreak += 1;
    }
    if (fresh.length === 0 && storeHasMore) {
      if (currentView !== "store") {
        renderStoreStatus();
        renderStoreFooter();
        return;
      }
      if (storeEmptyStreak < STORE_MAX_EMPTY_SKIPS) {
        renderStoreStatus();
        renderStoreFooter();
        zlibSearch(storeQuery, page + 1);
        return;
      }
      storePausedEmpty = true;
      if (storeRestoreFocus === "row") storeRestoreFocus = "footer";
    }
    if (storeResultCount === 0) {
      box.querySelectorAll(".result-row-skeleton").forEach((el) => el.remove());
      if (!storeHasMore && !storePartialEnd) box.innerHTML = `<div class="empty">No results.</div>`;
    }
    if (storePartialEnd && storeRestoreFocus === "row") storeRestoreFocus = "footer";
    renderStoreStatus();
    renderStoreFooter();
    updateStoreScrollChrome();
    if (storeHasMore && !storePausedEmpty && !storePageError && !storePartialEnd) {
      requestAnimationFrame(maybeLoadNextStorePage);
    }
  } catch (err) {
    if (seq !== zlibSearchSeq) return;
    storeLoading = false;
    storeLoadingPage = 0;
    box.querySelectorAll(".result-row-skeleton").forEach((el) => el.remove());
    if (page === 1 && storeResultCount === 0) {
      storeHasMore = false;
      errEl.classList.remove("store-warn");
      errEl.textContent = err.message;
      storePageError = err.message || "Search failed";
    } else {
      storePageError = err.message || "Failed to load more results";
    }
    if (storeRestoreFocus === "row") storeRestoreFocus = "footer";
    renderStoreStatus();
    renderStoreFooter();
  }
}

function maybeLoadNextStorePage() {
  if (currentView !== "store" || !storeHasMore || storeLoading || storePausedEmpty || storePageError || storePartialEnd || !storeQuery.trim()) return;
  const sentinel = $("#store-sentinel");
  if (!sentinel) return;
  if (sentinel.getBoundingClientRect().top <= window.innerHeight + 400) {
    zlibSearch(storeQuery, storePage + 1);
  }
}

const _storeSentinel = $("#store-sentinel");
const _hasIO = typeof IntersectionObserver !== "undefined";
if (_storeSentinel && _hasIO) {
  new IntersectionObserver(
    (entries) => { if (entries.some((e) => e.isIntersecting)) maybeLoadNextStorePage(); },
    { rootMargin: "0px 0px 400px 0px", threshold: 0 },
  ).observe(_storeSentinel);
}

function updateStoreScrollChrome() {
  const topBtn = $("#store-top-btn");
  const stickyBar = $("#store-sticky-bar");
  if (currentView !== "store") {
    if (topBtn) topBtn.hidden = true;
    if (stickyBar) stickyBar.classList.remove("is-stuck");
    return;
  }
  syncTopBtnLift();
  if (topBtn) topBtn.hidden = window.scrollY < 600;
  if (stickyBar) {
    const hdr = $(".content > header");
    const hdrSticky = hdr && getComputedStyle(hdr).position === "sticky";
    const headerH = hdrSticky ? Math.floor(hdr.getBoundingClientRect().height) : 0;
    const stuck = !stickyBar.hidden && window.scrollY > 10 && stickyBar.getBoundingClientRect().top <= headerH + 2;
    stickyBar.classList.toggle("is-stuck", stuck);
  }
  if (!_hasIO) maybeLoadNextStorePage();
}
window.addEventListener("scroll", updateStoreScrollChrome, { passive: true });
const _storeTopBtn = $("#store-top-btn");
if (_storeTopBtn) {
  _storeTopBtn.onclick = () => {
    const searchInput = $("#zlib-search");
    if (searchInput && !searchInput.hidden) searchInput.focus({ preventScroll: true });
    window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? "auto" : "smooth" });
  };
}
renderStoreChips();

function ratingLine(r) {
  return `★ ${r.rating || "?"}${r.quality ? ` / ${r.quality}` : ""}`;
}

const storeCoverSrc = (url, src) => {
  const safe = safeHttpUrl(url);
  if (!safe) return "";
  if (src === "libgen") return `/api/sources/libgen/cover?url=${encodeURIComponent(safe)}`;
  return safe;
};

function resultRow(r, rank) {
  const row = document.createElement("div");
  row.className = "result-row";
  row.tabIndex = 0;
  row.setAttribute("role", "button");
  row.dataset.zlibId = String(r.id);
  row.dataset.source = rowSource(r);
  if (r.in_library) row.dataset.inLibrary = "1";
  const coverSrc = storeCoverSrc(r.cover, rowSource(r));
  const badgeLabel = SOURCES[rowSource(r)]?.badge || r.source || "z-lib";
  row.innerHTML = `
    <span class="rank" aria-hidden="true">${rank}</span>
    <img loading="lazy" referrerpolicy="no-referrer" ${coverSrc ? `src="${esc(coverSrc)}"` : ""} alt="">
    <div class="result-main">
      <div class="result-title">${esc(r.name)}</div>
      <div class="result-authors">${esc(r.authors || "—")}</div>
      ${r.publisher ? `<div class="result-sub">${esc(r.publisher)}</div>` : ""}
    </div>
    <div class="result-meta">
      <span class="badge">${esc(badgeLabel)}</span>
      ${r.year ? `<span>Year: ${esc(r.year)}</span>` : ""}
      ${r.language ? `<span>Language: ${esc(r.language)}</span>` : ""}
      <span>File: ${esc((r.extension || "?").toUpperCase())}${r.size ? `, ${esc(r.size)}` : ""}</span>
      ${(r.rating || r.quality) ? `<span class="result-rating">${esc(ratingLine(r))}</span>` : ""}
    </div>`;
  const open = () => openDetail(r);
  row.querySelector("img")?.addEventListener("error", (e) => e.currentTarget.removeAttribute("src"));
  row.onclick = open;
  row.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } };
  const later = document.createElement("button");
  later.className = "btn-ghost queue-add";
  later.type = "button";
  later.title = "Add to download queue";
  later.onclick = async (e) => {
    e.stopPropagation();
    try {
      await enqueue(r);
      later.textContent = "Queued ✓";
      later.disabled = true;
    } catch (err) {
      $("#zlib-error").classList.remove("store-warn");
      $("#zlib-error").textContent = err.message;
    }
  };
  row.querySelector(".result-meta").append(later);
  paintStoreRow(row, r);
  return row;
}

/* shelf/download state on result rows — the queue button doubles as the state
   marker (accent when on shelf), patched in place by the 3s poller */
function paintStoreRow(row, r) {
  const job = queueMap.get(String(r.id));
  const onShelf = !!(r.in_library || row.dataset.inLibrary === "1" || job?.in_library);
  const status = onShelf ? "On shelf ✓" : storeStatus(job);
  const later = row.querySelector(".queue-add");
  if (later) {
    later.textContent = status || "Get later";
    later.disabled = !!status;
    later.classList.toggle("on-shelf", !!status && (onShelf || job?.status === "done"));
  }
}

function updateStoreRowStates() {
  if (currentView !== "store") return;
  document.querySelectorAll("#zlib-results .result-row[data-zlib-id]").forEach((row) => {
    paintStoreRow(row, {
      id: row.dataset.zlibId,
      source: row.dataset.source,
      in_library: row.dataset.inLibrary === "1",
    });
  });
}

/* ---------- book detail panel ---------- */
let detailBook = null;
function openDetail(r) {
  detailBook = r;
  const dlg = $("#detail-dialog");
  $("#detail-error").textContent = "";
  $("#detail-quota").textContent = "";
  const img = $("#detail-cover");
  img.removeAttribute("src");
  const coverSrc = storeCoverSrc(r.cover, rowSource(r));
  img.hidden = !coverSrc;
  if (coverSrc) { img.referrerPolicy = "no-referrer"; img.src = coverSrc; }
  img.onerror = () => { img.hidden = true; };
  $("#detail-title").textContent = r.name;
  $("#detail-authors").textContent = r.authors || "—";
  const dl = $("#detail-download");
  const initOnShelf = !!(r.in_library || queueMap.get(String(r.id))?.in_library);
  dl.disabled = initOnShelf;
  dl.textContent = initOnShelf ? "On shelf ✓" : "Get later";
  const link = $("#detail-zlib");
  link.hidden = true;  // third-party data: only http(s) becomes clickable
  if (r.url && /^https?:\/\//i.test(r.url)) {
    link.href = r.url;
    link.textContent = `Open on ${SOURCES[rowSource(r)]?.label || "source"}`;
    link.hidden = false;
  }
  const facts = $("#detail-facts");
  facts.innerHTML = "";
  const add = (k, v) => {
    if (!v) return;
    const dt = document.createElement("dt"); dt.textContent = k;
    const dd = document.createElement("dd"); dd.textContent = v;
    facts.append(dt, dd);
  };
  add("Publisher", r.publisher);
  add("Year", r.year);
  add("Language", r.language);
  add("File", (r.extension || "").toUpperCase() + (r.size ? `, ${r.size}` : ""));
  add("Rating", r.rating ? ratingLine(r) : "");
  add("ISBN", r.isbn);
  $("#detail-desc").textContent = r.description || "";
  $("#detail-desc").hidden = !r.description;
  if (!dlg.open) dlg.showModal();
  dlg.scrollTop = 0;
  loadRelated(r);
  refreshQueue();  // mirror any existing queue state for this book onto the button
  if (rowSource(r) === "zlib") {
    refreshQuota();
  } else {
    $("#detail-quota").textContent = "";  // LibGen: no account or quota
  }
}

$("#detail-download").onclick = async () => {
  if (!detailBook) return;
  const btn = $("#detail-download");
  btn.disabled = true;
  $("#detail-error").textContent = "";
  try { await enqueue(detailBook); }
  catch (err) { $("#detail-error").textContent = err.message; }
  btn.disabled = false;
};
$("#detail-close").onclick = () => $("#detail-dialog").close();
$("#detail-dialog").addEventListener("click", (e) => {
  if (e.target === e.currentTarget) e.currentTarget.close();  // backdrop click
});

async function loadRelated(r) {
  const section = $("#detail-related");
  const author = (r.authors || "").split(",")[0].trim();
  if (!author) { section.hidden = true; return; }
  const seq = ++relatedSearchSeq;  // decoupled from zlibSearchSeq so opening details never cancels infinite scroll
  $("#related-title").textContent = `More by ${author}`;
  $("#related-strip").innerHTML = `<div class="skeleton" style="height:96px"></div>`;
  section.hidden = false;
  try {
    const { results } = await api(`${SOURCES[rowSource(r)].search}?q=${encodeURIComponent(author)}`);
    if (seq !== relatedSearchSeq || detailBook?.id !== r.id) return;
    const rel = results.filter((b) => b.id !== r.id).slice(0, 6);
    if (!rel.length) { section.hidden = true; return; }
    const strip = $("#related-strip");
    strip.innerHTML = "";
    for (const b of rel) {
      const item = document.createElement("button");
      item.type = "button";
      item.className = "related-item";
      item.title = b.name;
      const coverSrc = storeCoverSrc(b.cover, rowSource(b));
      item.innerHTML = `
        ${coverSrc ? `<img loading="lazy" referrerpolicy="no-referrer" src="${esc(coverSrc)}" alt="">` : ""}
        <span class="related-name">${esc(b.name)}</span>`;
      item.querySelector("img")?.addEventListener("error", (e) => e.currentTarget.remove());
      item.onclick = () => openDetail(b);
      strip.append(item);
    }
  } catch { section.hidden = true; }
}

/* ---------- download queue (z-lib) ---------- */
const QUEUE_TERMINAL = ["done", "failed", "canceled"];
let queueTimer = null;

async function enqueue(r) {
  const j = await api(`${SOURCES[rowSource(r)].queue}`, { method: "POST", json: {
    id: r.id, name: r.name, authors: r.authors, cover: r.cover,
    extension: r.extension, size: r.size,
    isbn: r.isbn || "", year: r.year || "", language: r.language || "",
    publisher: r.publisher || "", description: r.description || "" } });
  if (j.status === "failed") await api(`/api/zlib/queue/${j.id}/retry`, { method: "POST" });
  queueMap.set(String(j.zlib_id), j);  // instant row feedback; poller refines
  refreshQueue();
  return j;
}

let prevQueueStatuses = new Map();
async function refreshQueue() {
  let jobs = [];
  try { ({ jobs } = await api("/api/zlib/queue")); } catch { /* signed out etc. */ }
  const finishedNow = jobs.some((j) => {
    const prev = prevQueueStatuses.get(j.id);
    return prev && prev !== j.status && (j.status === "done" || j.status === "failed");
  });
  prevQueueStatuses = new Map(jobs.map((j) => [j.id, j.status]));
  queueMap = new Map(jobs.map((j) => [String(j.zlib_id), j]));
  renderQueue(jobs);
  mirrorDetail(jobs);
  updateStoreRowStates();
  if (finishedNow || $("#downloads-dialog").open) refreshQuota();  // avoid polling CLI limits every 3s while idle/downloading
  const need = jobs.some((j) => !QUEUE_TERMINAL.includes(j.status)) || $("#downloads-dialog").open;
  if (need && !queueTimer) queueTimer = setInterval(refreshQueue, 3000);
  if (!need && queueTimer) { clearInterval(queueTimer); queueTimer = null; }
}

function barWidth(j) {
  if (j.status === "done" || j.status === "processing") return 100;
  if (j.status === "downloading") return j.bytes_total ? Math.round((j.bytes_done / j.bytes_total) * 100) : 100;
  return 0;
}

function jobStatusLine(j) {
  const bytes = j.bytes_done != null ? ` · ${fmtBytes(j.bytes_done)}${j.bytes_total ? ` / ${fmtBytes(j.bytes_total)}` : ""}` : "";
  switch (j.status) {
    case "queued": return `Queued${j.error ? ` · last error: ${j.error}` : ""}`;
    case "waiting_quota":
      return j.error || "Waiting for daily quota — retries automatically";
    case "downloading": return `Downloading${j.bytes_total ? ` ${Math.round((j.bytes_done / j.bytes_total) * 100)}%` : ""}${bytes}`;
    case "processing": return "Processing…";
    case "done": return "On shelf ✓";
    case "failed": return j.error || "Failed";
    default: return j.status;
  }
}

function renderQueue(jobs) {
  const list = $("#downloads-list");
  list.innerHTML = "";
  $("#downloads-empty").hidden = jobs.length > 0;
  for (const j of jobs) {
    const el = document.createElement("div");
    el.className = "queue-row";
    const initial = esc(((j.title || "?").trim()[0] || "?").toUpperCase());
    const coverSrc = storeCoverSrc(j.cover_url, j.source === "libgen" ? "libgen" : "zlib");
    el.innerHTML = `
      ${coverSrc
        ? `<img class="queue-cover" loading="lazy" referrerpolicy="no-referrer" src="${esc(coverSrc)}" alt="">`
        : `<div class="queue-cover generated" aria-hidden="true">${initial}</div>`}
      <div class="queue-main">
        <div class="queue-title">${j.source === "libgen" ? '<span class="badge">LibGen</span> ' : (j.source === "annas" ? '<span class="badge">AA (retired)</span> ' : "")}${esc(j.title || j.zlib_id)}</div>
        ${j.authors ? `<div class="result-sub">${esc(j.authors)}</div>` : ""}
        <div class="bar ${j.status === "downloading" && !j.bytes_total ? "indeterminate" : ""}${j.status === "processing" ? " indeterminate" : ""}"><div class="bar-fill" style="width:${barWidth(j)}%"></div></div>
        <div class="queue-state ${j.status === "failed" ? "failed" : ""}">${esc(jobStatusLine(j))}</div>
      </div>
      <div class="queue-actions"></div>`;
    const actions = el.querySelector(".queue-actions");
    el.querySelector("img.queue-cover")?.addEventListener("error", (e) => e.currentTarget.remove());
    if (j.status === "failed" && j.source !== "annas") {
      const retry = document.createElement("button");
      retry.className = "btn-ghost"; retry.type = "button"; retry.textContent = "Retry";
      retry.onclick = async () => { await api(`/api/zlib/queue/${j.id}/retry`, { method: "POST" }); refreshQueue(); };
      actions.append(retry);
    }
    if (!["downloading", "processing"].includes(j.status)) {
      const rm = document.createElement("button");
      rm.className = "btn-danger"; rm.type = "button"; rm.textContent = "✕";
      rm.setAttribute("aria-label", "Remove from queue");
      rm.onclick = async () => { await api(`/api/zlib/queue/${j.id}`, { method: "DELETE" }); refreshQueue(); };
      actions.append(rm);
    }
    list.append(el);
  }
  const n = jobs.filter((j) => !QUEUE_TERMINAL.includes(j.status)).length;
  $("#downloads-badge").hidden = !n;
  $("#downloads-badge").textContent = n;
}

/* quota lines: search header + detail/dialog lines share one refresh.
   Writing while hidden is harmless — skip visibility checks (ponytail). */
function refreshQuota() {
  if (!me_sources.zlib) { $("#downloads-quota").textContent = ""; return; }
  api("/api/zlib/limits").then((l) => {
    const q = quotaText(l);
    const t = $("#store-zlib-quota"); if (t) t.textContent = q;
    $("#downloads-quota").textContent = q;
    if (!detailBook || rowSource(detailBook) === "zlib") $("#detail-quota").textContent = q;
  }).catch(() => { /* unconfigured — surfaced on download */ });
}

function mirrorDetail(jobs) {
  if (!detailBook || !$("#detail-dialog").open) return;
  const btn = $("#detail-download");
  const j = jobs.find((x) => x.zlib_id === String(detailBook.id));
  if (detailBook.in_library || j?.in_library) {
    btn.textContent = "On shelf ✓";
    btn.disabled = true;
    return;
  }
  if (!j) { btn.textContent = "Get later"; btn.disabled = false; return; }
  btn.textContent = {
    queued: "Queued", waiting_quota: "Waiting for quota", downloading: "Downloading…",
    processing: "Processing…", done: "On shelf ✓", failed: "Failed — click to retry",
  }[j.status] || "Get later";
  btn.disabled = !["failed", "canceled"].includes(j.status);  // failed/canceled: click re-enqueues (retry)
}

$("#downloads-btn").onclick = () => {
  $("#downloads-dialog").showModal();
  refreshQueue();
  refreshQuota();
};
$("#downloads-close").onclick = () => $("#downloads-dialog").close();
$("#downloads-dialog").addEventListener("click", (e) => {
  if (e.target === e.currentTarget) e.currentTarget.close();  // backdrop click
});
$("#downloads-dialog").addEventListener("close", () => refreshQueue());  // re-evaluate polling

/* ---------- AI assistant chat ---------- */
let aiHistory = [];   // {role, content} — persisted in localStorage; server stores nothing
try {
  const saved = JSON.parse(lsGet("ai-history") || "[]");
  if (Array.isArray(saved)) aiHistory = saved.filter((m) => m && (m.role === "user" || m.role === "assistant") && typeof m.content === "string").slice(-20);
} catch {}
let aiPending = false;
let aiTyping = null;
let aiCtrl = null;
let aiStreamGen = 0;

function saveAiHistory() { lsSet("ai-history", JSON.stringify(aiHistory.slice(-20))); }
function appendAiMessageEl(role, text, actions = null) {
  const wrap = document.createElement("div");
  wrap.className = `ai-msg ${role === "user" ? "ai-user" : "ai-ai"}`;
  if (role === "user") {
    wrap.textContent = text;
  } else {
    const body = document.createElement("div");
    body.className = "ai-text";
    body.append(renderMarkdownDOM(text));
    wrap.append(body);
    if (actions && actions.length) {
      const cards = document.createElement("div");
      cards.className = "ai-actions";
      actions.forEach((a) => cards.append(aiActionCard(a)));
      wrap.append(cards);
    }
  }
  $("#ai-messages").append(wrap);
  return wrap;
}
function hydrateAiMessages() {
  const box = $("#ai-messages");
  if (box.childElementCount || !aiHistory.length) return;
  for (const m of aiHistory) appendAiMessageEl(m.role, m.content);
}

$("#ai-btn").onclick = () => {
  hydrateAiMessages();
  $("#ai-dialog").showModal();
  $("#ai-starters").hidden = aiHistory.length > 0 || aiPending;
  scrollAi();
  $("#ai-input").focus();
};
$("#ai-close").onclick = () => $("#ai-dialog").close();
$("#ai-clear").onclick = () => {
  aiStreamGen++;
  aiCtrl?.abort();
  aiHistory = [];
  saveAiHistory();
  $("#ai-messages").innerHTML = "";
  $("#ai-error").textContent = "";
  $("#ai-starters").hidden = false;
};
$("#ai-stop").onclick = () => { aiCtrl?.abort(); };
$("#ai-dialog").addEventListener("click", (e) => {
  if (e.target === e.currentTarget) e.currentTarget.close();  // backdrop click
});
document.querySelectorAll(".ai-starter").forEach((b) => { b.onclick = () => aiSend(b.textContent); });
$("#ai-form").onsubmit = (e) => {
  e.preventDefault();
  const text = $("#ai-input").value.trim();
  $("#ai-input").value = "";
  aiSend(text);
};

function scrollAi() {
  const box = $("#ai-messages");
  box.scrollTop = box.scrollHeight;
}

function setAiPending() {
  $("#ai-send").disabled = aiPending;
  $("#ai-input").disabled = aiPending;
  $("#ai-stop").hidden = !aiPending;
  if (aiPending && !aiTyping) {
    aiTyping = document.createElement("div");
    aiTyping.className = "ai-msg ai-ai ai-typing";
    aiTyping.setAttribute("aria-label", "AI is thinking");
    aiTyping.append(...[0, 1, 2].map(() => document.createElement("span")));
    $("#ai-messages").append(aiTyping);
  }
  if (!aiPending && aiTyping) { aiTyping.remove(); aiTyping = null; }
  scrollAi();
}

async function aiSend(text) {
  if (aiPending || !text) return;
  const gen = ++aiStreamGen;
  $("#ai-error").textContent = "";
  $("#ai-starters").hidden = true;
  appendAiMessageEl("user", text);
  aiHistory.push({ role: "user", content: text });
  saveAiHistory();
  aiPending = true;
  setAiPending();
  aiCtrl = new AbortController();
  let streamWrap = null, streamBody = null, accText = "";
  try {
    const r = await fetch("/api/ai/chat/stream", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Requested-With": "fetch" },
      body: JSON.stringify({ messages: aiHistory.slice(-16) }),
      signal: aiCtrl.signal,
    });
    if (gen !== aiStreamGen) return;
    if (r.status === 401) { logout(); throw new Error("signed out"); }
    if (!r.ok) {
      const errData = await r.json().catch(() => ({}));
      throw new Error(errData.detail || r.statusText);
    }
    const ctype = (r.headers.get("content-type") || "").toLowerCase();
    if (!ctype.includes("text/event-stream") || !r.body) {
      const out = await r.json();
      if (gen !== aiStreamGen) return;
      aiHistory.push({ role: "assistant", content: out.reply });
      saveAiHistory();
      appendAiMessageEl("assistant", out.reply, out.actions);
    } else {
      const reader = r.body.getReader();
      const dec = new TextDecoder();
      let buf = "", finalDone = null;
      const processLine = (line) => {
        if (gen !== aiStreamGen || !line.startsWith("data:")) return;
        const payload = line.slice(5).trim();
        if (!payload) return;
        let ev;
        try { ev = JSON.parse(payload); } catch { return; }
        if (ev.error) throw new Error(ev.error);
        if (ev.delta) {
          if (aiTyping) { aiTyping.remove(); aiTyping = null; }
          if (!streamWrap) {
            streamWrap = document.createElement("div");
            streamWrap.className = "ai-msg ai-ai";
            streamBody = document.createElement("div");
            streamBody.className = "ai-text";
            streamWrap.append(streamBody);
            $("#ai-messages").append(streamWrap);
          }
          accText += ev.delta;
          streamBody.textContent = accText;
          scrollAi();
        }
        if (ev.done) finalDone = ev;
      };
      while (true) {
        const { done, value } = await reader.read();
        if (gen !== aiStreamGen) return;
        if (done) {
          buf += dec.decode();
          for (const tail of buf.split("\n")) processLine(tail);
          break;
        }
        buf += dec.decode(value, { stream: true });
        const lines = buf.split("\n");
        buf = lines.pop() || "";
        for (const line of lines) processLine(line);
      }
      if (gen !== aiStreamGen) return;
      const reply = finalDone?.reply || accText || "(empty reply)";
      const actions = finalDone?.actions || [];
      aiHistory.push({ role: "assistant", content: reply });
      saveAiHistory();
      if (streamWrap) {
        streamBody.innerHTML = "";
        streamBody.append(renderMarkdownDOM(reply));
        if (actions.length) {
          const cards = document.createElement("div");
          cards.className = "ai-actions";
          actions.forEach((a) => cards.append(aiActionCard(a)));
          streamWrap.append(cards);
        }
      } else {
        appendAiMessageEl("assistant", reply, actions);
      }
      scrollAi();
    }
  } catch (e) {
    if (gen !== aiStreamGen) return;
    if (e.name === "AbortError") {
      if (accText) {
        const stoppedReply = accText + " (stopped)";
        aiHistory.push({ role: "assistant", content: stoppedReply });
        saveAiHistory();
        if (streamBody) {
          streamBody.innerHTML = "";
          streamBody.append(renderMarkdownDOM(stoppedReply));
        }
      }
    } else {
      if (streamWrap) streamWrap.remove();
      $("#ai-error").textContent = e.message;
    }
  } finally {
    aiCtrl = null;
    aiPending = false;
    setAiPending();
  }
}

function aiActionCard(a) {
  if (a.type === "remetadata" || a.type === "refetch_cover" || a.type === "update_meta") {
    return aiMetaCard(a);  // metadata/cover cards live below
  }
  const row = document.createElement("div");
  row.className = "ai-action";
  const main = document.createElement("div");
  main.className = "ai-action-main";
  const apply = document.createElement("button");
  apply.className = "btn-primary"; apply.type = "button";
  const dismiss = document.createElement("button");
  dismiss.className = "btn-ghost"; dismiss.type = "button"; dismiss.textContent = "Dismiss";
  dismiss.onclick = () => row.remove();

  if (a.type === "queue") {
    const src = a.source === "libgen" ? "libgen" : (a.source === "zlibrary" || a.source === "zlib" ? "zlib" : a.source);
    const queueUrl = SOURCES[src]?.queue || `/api/sources/${encodeURIComponent(a.source)}/queue`;
    main.innerHTML = `
      <div class="ai-action-title">${esc(a.name || a.id)}</div>
      <div class="result-sub">${esc([a.authors, (a.extension || "").toUpperCase(), a.size].filter(Boolean).join(" · "))}</div>`;
    apply.textContent = "Add to queue";
    apply.onclick = async () => {
      apply.disabled = true;
      try {
        let j = await api(queueUrl, { method: "POST", json: {
          id: a.id, name: a.name, authors: a.authors, cover: a.cover,
          extension: a.extension, size: a.size,
          isbn: a.isbn || "", year: a.year || "", language: a.language || "",
          publisher: a.publisher || "", description: a.description || "" } });
        if (j.status === "failed") {  // same as the manual Get-later path
          j = await api(`/api/zlib/queue/${j.id}/retry`, { method: "POST" });
        }
        if (j.status === "failed") {
          main.innerHTML = `<div class="ai-action-title">${esc(a.name || a.id)}</div>
            <div class="ai-warn">${esc(j.error || "The queue rejected this item")}</div>`;
        } else {
          main.innerHTML = `<div class="ai-action-title">${esc(a.name || a.id)}</div>
            <div class="ai-done">Queued ✓ — see Downloads</div>`;
        }
        apply.remove(); dismiss.remove();
        refreshQueue();
      } catch (e) {
        apply.disabled = false;
        $("#ai-error").textContent = e.message;
      }
    };
  } else if (a.type === "collection_create" || a.type === "collection_add") {
    const n = (a.book_ids || []).length;
    const label = a.type === "collection_create"
      ? `Create collection "${a.name}"${n ? ` with ${n} book${n === 1 ? "" : "s"}` : ""}`
      : `Add ${n} book${n === 1 ? "" : "s"} to collection #${a.collection_id}`;
    main.innerHTML = `<div class="ai-action-title">${esc(label)}</div>`;
    apply.textContent = "Apply";
    // ids may be stale/hallucinated (shelf context is truncated) — apply what
    // works, report the rest, and never re-create on retry (that would 409)
    let cid = a.collection_id, created = false, reused = false, failed = [...(a.book_ids || [])];
    const applyMissing = async () => {
      if (a.type === "collection_create" && !created) {
        try {
          cid = (await api("/api/collections", { method: "POST", json: { name: a.name } })).id;
        } catch (e) {
          // 409: a same-named collection exists — file the books into it
          if (e.status !== 409 && !/already exists/i.test(e.message || "")) throw e;
          const cols = await api("/api/collections");
          const found = cols.find((c) => c.name.toLowerCase() === a.name.toLowerCase());
          if (!found) throw e;
          cid = found.id; reused = true;
        }
        created = true;
      }
      const still = [];
      for (const bid of failed) {
        try { await api(`/api/collections/${cid}/books`, { method: "POST", json: { book_id: bid } }); }
        catch (e) { still.push(bid); }
      }
      failed = still;
      loadCollections();
      return failed.length;
    };
    apply.onclick = async () => {
      apply.disabled = true;
      try {
        const missing = await applyMissing();
        if (!missing) {
          main.innerHTML = `<div class="ai-action-title">${esc(label)}</div>
            <div class="ai-done">${reused ? "Added to existing ✓" : "Done ✓"}</div>`;
          apply.remove(); dismiss.remove();
        } else {
          main.innerHTML = `<div class="ai-action-title">${esc(label)}</div>
            <div class="ai-warn">${missing} of ${n} couldn't be added — not on your shelf?</div>`;
          apply.disabled = false; apply.textContent = "Retry missing";
        }
      } catch (e) {  // creation itself failed — retry is safe (nothing created)
        apply.disabled = false;
        $("#ai-error").textContent = e.message;
      }
    };
  } else {
    return document.createDocumentFragment();  // unknown type — skip silently
  }
  row.append(main, apply, dismiss);
  return row;
}

function aiMetaCard(a) {
  const row = document.createElement("div");
  row.className = "ai-action";
  const main = document.createElement("div");
  main.className = "ai-action-main";
  const apply = document.createElement("button");
  apply.className = "btn-primary"; apply.type = "button";
  const dismiss = document.createElement("button");
  dismiss.className = "btn-ghost"; dismiss.type = "button"; dismiss.textContent = "Dismiss";
  dismiss.onclick = () => row.remove();
  const bid = a.book_id;
  const label = a.type === "remetadata"
    ? `Re-fetch metadata for #${bid}${a.query ? ` — hint: "${a.query}"` : ""}`
    : a.type === "refetch_cover" ? `Re-fetch cover for #${bid}`
    : "Correct book fields";
  main.innerHTML = `<div class="ai-action-title">${esc(label)}</div>`;
  if (a.type === "update_meta") {
    const diffBox = document.createElement("div");
    main.append(diffBox);
    api(`/api/books/${bid}`).then((b) => {  // honest old → new diff from the shelf
      diffBox.innerHTML = Object.entries(a.fields).map(([k, v]) =>
        `<div class="ai-diff">${esc(k)}: ${esc(String(b[k] ?? "—"))} → <b>${esc(String(v))}</b></div>`).join("");
    }).catch(() => {
      diffBox.innerHTML = Object.entries(a.fields).map(([k, v]) =>
        `<div class="ai-diff">${esc(k)} → <b>${esc(String(v))}</b></div>`).join("");
    });
  }
  apply.textContent = a.type === "refetch_cover" ? "Re-fetch" : "Apply";
  apply.onclick = async () => {
    apply.disabled = true;
    try {
      if (a.type === "remetadata") {
        const out = await api(`/api/books/${bid}/remetadata`, { method: "POST", json: { query: a.query || "" } });
        const line = out.before.title !== out.after.title
          ? `${esc(out.before.title)} → <b>${esc(out.after.title)}</b>`
          : `refreshed ✓${out.changed && out.changed.length ? ` (${out.changed.length} fields)` : ""}`;
        main.innerHTML = `<div class="ai-action-title">${esc(label)}</div><div class="ai-done">${line}</div>`;
      } else if (a.type === "refetch_cover") {
        const out = await api(`/api/books/${bid}/cover`, { method: "POST", json: {} });
        main.innerHTML = `<div class="ai-action-title">${esc(label)}</div>
          <div class="ai-done">${out.updated ? "Cover updated ✓" : "No better cover found"}</div>`;
      } else {
        await api(`/api/books/${bid}`, { method: "PATCH", json: a.fields });
        main.innerHTML = `<div class="ai-action-title">${esc(label)}</div><div class="ai-done">Fields updated ✓</div>`;
      }
      apply.remove(); dismiss.remove();
      rerenderView();
    } catch (e) {
      apply.disabled = false;
      $("#ai-error").textContent = e.message;
    }
  };
  row.append(main, apply, dismiss);
  return row;
}

/* ---------- reader ---------- */
function openReader(id, cfi = "") {
  const q = cfi ? `&cfi=${encodeURIComponent(cfi)}` : "";
  location.assign(`/reader.html?id=${id}${q}`);
}
function downloadNotes(id) {  // server sets Content-Disposition — plain navigation downloads
  location.assign(`/api/annotations/export.md?book_id=${id}`);
}

/* ---------- home ---------- */
async function loadHome() {
  const books = await api("/api/books");
  const total = books.length;
  const bytes = books.reduce((s, b) => s + (b.size || 0), 0);
  const fromStore = books.filter((b) => b.source === "zlibrary" || b.source === "libgen" || b.source === "annas-archive").length;
  const shared = books.filter((b) => b.shared_by).length;
  const stats = [
    ["Books on shelf", String(total)],
    ["Library size", fmtBytes(bytes) || "0 kB"],
    ["From the store", String(fromStore)],
    ["Shared with me", String(shared)],
  ];
  $("#home-stats").innerHTML = stats.map(([label, num]) =>
    `<div class="stat"><div class="stat-num">${esc(num)}</div><div class="stat-label">${esc(label)}</div></div>`).join("");
  loadReadingStats();
  loadGoals();
  notebook.loadHomeReview();
  $("#home-empty").hidden = !!total;
  const reading = books.filter((b) => (b.progress_pct ?? 0) > 0 && b.progress_pct < 100);
  $("#home-reading-sec").hidden = !reading.length;
  fillTiles($("#reading-strip"), reading);
  const recent = books.slice(0, 12);
  $("#home-recent-sec").hidden = !recent.length;
  fillTiles($("#recent-strip"), recent);
  const line = $("#home-queue-line");
  try {
    const { jobs } = await api("/api/zlib/queue");
    const active = jobs.filter((j) => !QUEUE_TERMINAL.includes(j.status)).length;
    const failed = jobs.filter((j) => j.status === "failed").length;
    const parts = [];
    if (active) parts.push(`${active} download${active > 1 ? "s" : ""} in progress`);
    if (failed) parts.push(`${failed} failed — open Downloads to retry`);
    line.textContent = parts.join(" · ");
    line.hidden = !parts.length;
  } catch { line.hidden = true; }
}

async function loadReadingStats() {
  const box = $("#home-reading-stats");
  let s;
  try { s = await api("/api/stats"); } catch { box.hidden = true; return; }
  const hasData = s.minutes_total > 0 || s.finished_year > 0;
  box.hidden = !hasData;
  if (!hasData) return;
  const max = Math.max(...s.days.map((d) => d.minutes), 1);
  const bars = s.days.map((d) =>
    `<div class="stat-bar" style="height:${Math.max(4, Math.round((d.minutes / max) * 100))}%" title="${esc(d.date)}: ${d.minutes} min (est.)"></div>`).join("");
  const nums = [
    [`${s.minutes_month}`, "min this month (est.)"],
    [`${s.streak_days}`, s.streak_days === 1 ? "day streak" : "day streaks"],
    [`${s.finished_year}`, s.finished_year === 1 ? "book finished" : "books finished"],
  ].map(([n, l]) => `<div class="stat"><div class="stat-num">${esc(n)}</div><div class="stat-label">${esc(l)}</div></div>`).join("");
  const top = s.top_books.length
    ? `<div class="stat-top">${s.top_books.map((b) =>
        `<div class="stat-top-row"><span class="stat-top-title">${esc(b.title)}</span><span class="stat-top-min">${b.minutes} min</span></div>`).join("")}</div>`
    : "";
  box.innerHTML = `<div class="stats">${nums}</div><div class="stat-bars" role="img" aria-label="Reading minutes, last 30 days">${bars}</div>${top}`;
}

function applyMe(me) {
  $("#user-name").textContent = me.username;
  $("#tab-settings").hidden = false;
  me_role = me.role;
  me_has_password = me.has_password !== false;
  me_oidc_linked = !!me.oidc_linked;
  me_oidc_enabled = !!me.oidc_enabled;
  me_oidc_name = me.oidc_name || "Pocket ID";
  document.querySelector('.admin-tab[data-tab="sso"]').hidden = !(me_oidc_enabled || me_oidc_linked);
  document.querySelectorAll('.admin-tab[data-tab="users"],.admin-tab[data-tab="settings"],.admin-tab[data-tab="zlib"]')
    .forEach((b) => { b.hidden = me_role !== "admin"; });
  me_kindle = !!me.kindle;
  me_email = me.email || "";
  me_smtp_ready = !!me.smtp_ready;
  me_devices = me.devices || [];
  // devices but no send button => admin SMTP missing; say why instead of a dead-end
  $("#smtp-hint").hidden = !(me_devices.length && !me_kindle);
  me_id = me.id;
  me_sources = me.sources || me_sources;
  $("#ai-btn").hidden = !me_sources.ai;
}

async function refreshMe() {
  try {
    const me = await api("/api/me");
    applyMe(me);
  } catch {}
}

/* ---------- boot ---------- */
async function boot() {
  try { localStorage.removeItem("token"); } catch {}
  const qs = new URLSearchParams(location.search);
  const sso = qs.get("sso");
  const ssoError = qs.get("sso_error");
  const ssoOk = qs.get("sso_ok");
  const ssoTab = qs.get("tab");
  if (sso || ssoError || ssoOk || ssoTab) {
    history.replaceState(null, "", location.pathname);
  }
  try {
    const me = await api("/api/me", { noLogout: true });
    try { localStorage.setItem("logged_in", "1"); } catch {}
    $("#auth-view").hidden = true;
    $("#app-view").hidden = false;
    applyMe(me);
    refreshOfflineIds();
    loadCollections();
    loadSmartShelves();
    if (sso === "linked" || ssoTab === "sso") {
      show("admin", null, false, true);
      setAdminTab("sso", true);
      if (ssoError) adminError(ssoError);
    } else if (!routeFromHash()) {
      show("home");
    }
    refreshQueue();  // badge + resume polling if jobs are active
    if (currentView !== "home" && currentView !== "notebook") notebook.refreshDueBadge();
    window.__booted = true;
  } catch (e) {
    let wasLoggedIn = false;
    try { wasLoggedIn = localStorage.getItem("logged_in") === "1"; } catch {}
    if (e.status === 401 || !wasLoggedIn) {
      try { localStorage.removeItem("logged_in"); } catch {}
      if (e.status === 401) {
        try { await caches?.delete?.("bookplate-api-v1"); } catch {}
        try { navigator.serviceWorker?.controller?.postMessage({ type: "CLEAR_API_CACHE" }); } catch {}
      }
      $("#auth-view").hidden = false;
      $("#app-view").hidden = true;
      await loadAuthConfig();
      if (ssoError) $("#auth-error").textContent = ssoError;
      if (ssoOk) {
        $("#auth-ok").textContent = ssoOk;
        $("#auth-ok").hidden = false;
      }
      window.__booted = true;  // boot-fail watchdog stands down
      return;
    }
    // offline: previously logged in → show the cached shelf anyway; shell + books +
    // covers come from the SW cache.
    $("#auth-view").hidden = true;
    $("#app-view").hidden = false;
    refreshOfflineIds();
    show("home");
    window.__booted = true;
    loadHome().catch((err) => {
      $("#home-stats").innerHTML = `<div class="empty">Couldn’t load your library — ${esc(err.message || "network error")}.</div>`;
    });
  }
}
$("#logout-btn").onclick = logout;
$("#home-review-btn")?.addEventListener("click", () => {
  notebookTab = "review";
  show("notebook");
});
boot();

/* ---------- wishlist ---------- */
async function loadWishlist() {
  $("#wl-error").textContent = "";
  let items = [];
  try { items = await api("/api/wishlist"); }
  catch (err) { $("#wl-error").textContent = err.message; return; }
  $("#wishlist-count").textContent = items.length ? `${items.length} item${items.length === 1 ? "" : "s"}` : "";
  $("#wishlist-empty").hidden = items.length > 0;
  const box = $("#wishlist-list");
  box.innerHTML = "";
  for (const it of items) {
    const card = document.createElement("div");
    card.className = "wl-card";
    const info = document.createElement("div");
    info.className = "wl-info";
    const title = document.createElement("div");
    title.className = "wl-title";
    title.textContent = it.title || "Untitled";
    const metaParts = [it.authors, it.series ? `${it.series}${it.series_index != null ? ` #${it.series_index}` : ""}` : "", it.isbn ? `ISBN ${it.isbn}` : "", it.source && it.source !== "manual" ? `via ${it.source}` : ""].filter(Boolean);
    const meta = document.createElement("div");
    meta.className = "result-sub";
    meta.textContent = metaParts.join(" · ");
    info.append(title, meta);
    if (it.notes) {
      const notes = document.createElement("div");
      notes.className = "wl-notes";
      notes.textContent = it.notes;
      info.append(notes);
    }
    const acts = document.createElement("div");
    acts.className = "au-actions";
    const findBtn = document.createElement("button");
    findBtn.type = "button";
    findBtn.className = "btn-primary";
    findBtn.textContent = "Find in Store";
    findBtn.onclick = () => {
      const q = `${it.title || ""} ${it.authors || ""}`.trim();
      $("#zlib-search").value = q;
      show("store");
      if (q && (me_sources.zlib || me_sources.libgen)) zlibSearch(q, 1);
    };
    const rmBtn = document.createElement("button");
    rmBtn.type = "button";
    rmBtn.className = "btn-ghost";
    rmBtn.textContent = "Remove";
    rmBtn.onclick = async () => {
      try {
        await api(`/api/wishlist/${it.id}`, { method: "DELETE" });
        loadWishlist();
      } catch (err) { $("#wl-error").textContent = err.message; }
    };
    acts.append(findBtn, rmBtn);
    card.append(info, acts);
    box.append(card);
  }
}

$("#wl-form").onsubmit = async (e) => {
  e.preventDefault();
  $("#wl-error").textContent = "";
  const title = $("#wl-title").value.trim();
  if (!title) return;
  try {
    await api("/api/wishlist", {
      method: "POST",
      json: {
        title,
        authors: $("#wl-authors").value.trim(),
        isbn: $("#wl-isbn").value.trim(),
        notes: $("#wl-notes").value.trim(),
      },
    });
    $("#wl-form").reset();
    loadWishlist();
    toast("Added to wishlist", "ok");
  } catch (err) { $("#wl-error").textContent = err.message; }
};

/* ---------- settings (all users; admin-only sub-tabs gated in boot) ---------- */
const VALID_ADMIN_TABS = ["devices", "account", "api", "import", "sso", "users", "settings", "zlib"];
const VALID_DOCS_TABS = ["api", "mcp", "opds", "kindle", "kobo", "selfhost", "admin", "faq"];

/* ----- API tokens (all users) ----- */
async function loadTokens() {
  let toks = [];
  try { toks = await api("/api/tokens"); } catch (e) { return adminFail(e); }
  const box = $("#token-list");
  box.innerHTML = "";
  $("#token-empty").hidden = toks.length > 0;
  for (const t of toks) {
    const row = document.createElement("div");
    row.className = "admin-row";
    row.innerHTML = `<div class="au-email">${esc(t.label || "token")}</div>
      <span class="result-sub">created ${esc(t.created_at || "")}</span>
      <span class="au-actions"></span>`;
    const act = row.querySelector(".au-actions");
    const rm = document.createElement("button");
    rm.className = "btn-danger"; rm.type = "button"; rm.textContent = "Revoke";
    rm.onclick = async () => {
      if (await confirmDialog("Revoke token?", "External tools using it will stop working.", "Revoke")) {
        await api(`/api/tokens/${t.id}`, { method: "DELETE" });
        loadTokens();
      }
    };
    act.append(rm);
    box.append(row);
  }
}

$("#token-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    const out = await api("/api/tokens", { method: "POST", json: { label: $("#token-label").value } });
    const shown = $("#token-shown");
    shown.hidden = false;
    shown.innerHTML = `Token for ${esc(out.label || "external tool")} — copy now, shown once: <code>${esc(out.token)}</code>`;
    $("#token-label").value = "";
    loadTokens();
  } catch (err) { adminFail(err); }
};

document.querySelectorAll("#admin-view .admin-tab[data-tab]").forEach((b) => {
  b.onclick = () => setAdminTab(b.dataset.tab);
});
function setAdminTab(tab, fromHash = false) {
  let clamped = false;
  if (!VALID_ADMIN_TABS.includes(tab)) { tab = "devices"; clamped = true; }
  if (me_role !== "admin" && !["devices", "account", "api", "import", "sso"].includes(tab)) { tab = "devices"; clamped = true; }
  adminTab = tab;
  document.querySelectorAll("#admin-view .admin-tab[data-tab]").forEach((b) => {
    const active = b.dataset.tab === tab;
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", String(active));
  });
  ["devices", "account", "users", "settings", "zlib", "api", "import", "sso"].forEach((t) => { $(`#admin-${t}`).hidden = t !== tab; });
  $("#admin-error").textContent = "";
  if (currentView === "admin" && (!fromHash || clamped)) syncHash("admin");
  if (tab === "devices") { loadDevices(); loadKoboConfig(); }
  if (tab === "account") {
    $("#account-email").value = me_email || "";
    $("#pw-current-wrap").hidden = !me_has_password;
    $("#pw-current").required = me_has_password;
  }
  if (tab === "users") loadAdminUsers();
  if (tab === "settings") loadAdminSettings();
  if (tab === "zlib") loadAdminZlib();
  if (tab === "api") loadTokens();
  if (tab === "import") loadHardcoverConfig();
  if (tab === "sso") loadUserSso();
}

/* ----- Import & Sync tab (Goodreads/StoryGraph, Calibre, Hardcover scrobbling) ----- */
$("#import-gr-form").onsubmit = async (e) => {
  e.preventDefault();
  const file = $("#import-gr-file").files[0];
  if (!file) return;
  const outEl = $("#import-gr-result");
  outEl.textContent = "Importing CSV…";
  adminError("");
  try {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("add_unmatched_to_wishlist", $("#import-gr-wishlist").checked ? "true" : "false");
    const res = await xhr("POST", "/api/import/goodreads", { body: fd });
    outEl.textContent = `Imported (${res.format_detected}): ${res.matched}/${res.total_rows} matched, ${res.updated} updated, ${res.wishlisted} wishlisted, ${res.skipped} skipped.`;
    $("#import-gr-file").value = "";
    toast("CSV import finished", "ok");
  } catch (err) {
    outEl.textContent = "";
    adminFail(err);
  }
};

$("#import-calibre-form").onsubmit = async (e) => {
  e.preventDefault();
  const file = $("#import-calibre-file").files[0];
  if (!file) return;
  const outEl = $("#import-calibre-result");
  outEl.textContent = "Importing Calibre database…";
  adminError("");
  try {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("add_unmatched_to_wishlist", $("#import-calibre-wishlist").checked ? "true" : "false");
    const res = await xhr("POST", "/api/import/calibre", { body: fd });
    outEl.textContent = `Imported Calibre DB: ${res.matched}/${res.total_books} matched, ${res.updated} updated, ${res.wishlisted} wishlisted, ${res.skipped} skipped.`;
    $("#import-calibre-file").value = "";
    toast("Calibre import finished", "ok");
  } catch (err) {
    outEl.textContent = "";
    adminFail(err);
  }
};

async function loadHardcoverConfig() {
  try {
    const cfg = await api("/api/integrations/hardcover");
    $("#hc-enabled").checked = !!cfg.enabled;
    $("#hc-token").value = "";
    $("#hc-token").placeholder = cfg.configured
      ? `Saved (${cfg.token_hint}) — paste to replace`
      : "Paste your Hardcover Bearer token";
    $("#hc-clear").hidden = !cfg.configured;
    $("#hc-status").textContent = cfg.configured
      ? `Configured (${cfg.token_hint}) · ${cfg.enabled ? "Enabled" : "Paused"}${cfg.last_sync_at ? ` · Last synced ${cfg.last_sync_at}` : ""}`
      : "Not configured.";
  } catch (err) { adminFail(err); }
}

$("#hc-scrobble-form").onsubmit = async (e) => {
  e.preventDefault();
  adminError("");
  try {
    await api("/api/integrations/hardcover", {
      method: "PUT",
      json: {
        token: $("#hc-token").value.trim(),
        enabled: $("#hc-enabled").checked,
      },
    });
    await loadHardcoverConfig();
    toast("Hardcover sync saved", "ok");
  } catch (err) { adminFail(err); }
};

$("#hc-clear").onclick = async () => {
  adminError("");
  try {
    await api("/api/integrations/hardcover", { method: "DELETE" });
    await loadHardcoverConfig();
    toast("Hardcover disconnected");
  } catch (err) { adminFail(err); }
};
$("#email-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    const out = await api("/api/me/email", { method: "PUT", json: { email: $("#account-email").value.trim() } });
    me_email = out.email || "";
    $("#account-email").value = me_email;
    adminError("");
    toast(me_email ? "Email updated" : "Email cleared", "ok");
  } catch (err) { adminFail(err); }
};
$("#password-form").onsubmit = async (e) => {
  e.preventDefault();
  const np = $("#pw-new").value, cp = $("#pw-confirm").value;
  if (np !== cp) { adminError("New passwords do not match"); return; }
  try {
    await api("/api/auth/password", { method: "POST", json: { current_password: $("#pw-current").value, new_password: np } });
    $("#pw-current").value = ""; $("#pw-new").value = ""; $("#pw-confirm").value = "";
    me_has_password = true;
    $("#pw-current-wrap").hidden = false;
    adminError("");
    toast("Password updated", "ok");
  } catch (err) { adminFail(err); }
};
$("#logout-all-btn").onclick = async () => {
  if (!(await confirmDialog("Sign out everywhere?", "Revoke sessions on every browser and device (including this one)?", "Sign out everywhere"))) return;
  try {
    await api("/api/auth/logout-all", { method: "POST" });
    await logout();
  } catch (err) { adminFail(err); }
};
const adminFail = (e) => { $("#admin-error").textContent = e.message; };
const adminError = (msg) => { $("#admin-error").textContent = msg || ""; };

/* ----- SSO tab (per-user link/unlink) ----- */
function loadUserSso() {
  const name = me_oidc_name || "Pocket ID";
  $("#sso-link-btn").textContent = `Link ${name}`;
  $("#sso-status-line").textContent = me_oidc_linked
    ? `Your Bookplate account is linked to ${name}.`
    : `Your Bookplate account is not linked to ${name}.`;
  $("#sso-link-btn").hidden = me_oidc_linked || !me_oidc_enabled;
  $("#sso-unlink-btn").hidden = !me_oidc_linked;
  $("#sso-unlink-btn").disabled = !me_has_password;
  $("#sso-pw-hint").hidden = me_has_password;
}
$("#sso-link-btn").onclick = async () => {
  try {
    const out = await api("/api/auth/oidc/link", { method: "POST" });
    const target = safeHttpUrl(out.url);
    if (!target) throw new Error("invalid SSO redirect URL");
    location.assign(target);
  } catch (e) { adminFail(e); }
};
$("#sso-unlink-btn").onclick = async () => {
  if (!await confirmDialog("Unlink SSO?", `You will no longer be able to sign in with ${me_oidc_name}.`, "Unlink")) return;
  try {
    await api("/api/auth/oidc/link", { method: "DELETE" });
    me_oidc_linked = false;
    loadUserSso();
  } catch (e) { adminFail(e); }
};

/* ---------- docs ---------- */
async function loadDocs() {
  try {
    const r = await fetch("/docs.html");
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    $("#docs-body").innerHTML = await r.text();
    docsLoaded = true;
    setDocsTab(docsTab, true);
  } catch (e) {
    $("#docs-error").textContent = `Couldn't load the documentation (${e.message}). Reload to retry.`;
  }
}
function setDocsTab(tab, fromHash = false) {
  const clamped = !VALID_DOCS_TABS.includes(tab);
  if (clamped) tab = "api";
  docsTab = tab;
  document.querySelectorAll("#docs-view .admin-tab").forEach((b) =>
    b.classList.toggle("active", b.dataset.doc === tab));
  document.querySelectorAll("#docs-body > section").forEach((s) => { s.hidden = s.dataset.doc !== tab; });
  $("#docs-error").textContent = "";
  if (currentView === "docs" && (!fromHash || clamped)) syncHash("docs");
  if (!docsLoaded) loadDocs();
}
document.querySelectorAll("#docs-view .admin-tab").forEach((b) => {
  b.onclick = () => setDocsTab(b.dataset.doc);
});

/* ----- kindle devices tab (every user) ----- */
async function loadDevices() {
  const box = $("#device-list");
  let devs;
  try { devs = await api("/api/kindle/devices"); }
  catch (e) { box.textContent = e.message; return; }
  me_devices = devs;
  box.innerHTML = devs.length ? "" : "No devices yet — add your Kindle's @kindle.com address above.";
  for (const d of devs) {
    const row = document.createElement("div");
    row.className = "admin-row";
    row.innerHTML = `<strong>${esc(d.label)}</strong><span class="au-email">${esc(d.email)}</span>`;
    const del = document.createElement("button");
    del.type = "button";
    del.className = "btn-ghost";
    del.textContent = "Delete";
    del.onclick = async () => {
      try { await api(`/api/kindle/devices/${d.id}`, { method: "DELETE" }); loadDevices(); refreshMe(); }
      catch (e) { adminFail(e); }
    };
    row.appendChild(del);
    box.appendChild(row);
  }
}
$("#device-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    await api("/api/kindle/devices", { method: "POST", json: {
      label: $("#nd-label").value.trim(), email: $("#nd-email").value.trim() } });
    $("#nd-label").value = ""; $("#nd-email").value = "";
    loadDevices(); refreshMe();  // refreshMe re-gates the shelf's Kindle buttons
  } catch (err) { adminFail(err); }
};

/* ----- Kobo Sync card (under Settings -> Kindle devices) ----- */
let koboConfigState = null;
let koboShelfChoices = { collections: [], smart_shelves: [] };

function renderKoboShelfSelect(selectedType, selectedId) {
  const wrap = $("#kobo-shelf-id-wrap");
  const sel = $("#kobo-shelf-id");
  if (selectedType !== "collection" && selectedType !== "smart_shelf") {
    wrap.hidden = true;
    sel.innerHTML = "";
    return;
  }
  const items = selectedType === "collection" ? koboShelfChoices.collections : koboShelfChoices.smart_shelves;
  wrap.hidden = false;
  sel.innerHTML = "";
  if (!items.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = selectedType === "collection" ? "No collections yet" : "No smart shelves yet";
    sel.append(opt);
    return;
  }
  for (const item of items) {
    const opt = document.createElement("option");
    opt.value = String(item.id);
    opt.textContent = item.name;
    if (selectedId != null && Number(selectedId) === Number(item.id)) opt.selected = true;
    sel.append(opt);
  }
}

async function loadKoboConfig() {
  const statusEl = $("#kobo-status-line");
  try {
    const [cfg, cols, shelves] = await Promise.all([
      api("/api/kobo/config"),
      api("/api/collections").catch(() => []),
      api("/api/smart-shelves").catch(() => []),
    ]);
    koboConfigState = cfg;
    koboShelfChoices = {
      collections: Array.isArray(cols) ? cols : [],
      smart_shelves: Array.isArray(shelves) ? shelves : [],
    };
    const configured = Boolean(cfg.configured);
    $("#kobo-gen-btn").textContent = configured ? "Rotate sync URL" : "Generate sync URL";
    $("#kobo-revoke-btn").hidden = !configured;
    $("#kobo-config-form").hidden = !configured;
    if (!configured) {
      statusEl.textContent = "Not configured yet — generate a sync URL to connect your Kobo.";
      return;
    }
    $("#kobo-enabled").checked = Boolean(cfg.enabled);
    $("#kobo-shelf-type").value = cfg.shelf_type || "all";
    $("#kobo-kepub").checked = Boolean(cfg.kepub_enabled);
    renderKoboShelfSelect(cfg.shelf_type || "all", cfg.shelf_id);
    const syncText = cfg.last_sync_at ? `last sync ${cfg.last_sync_at}` : "never synced";
    const prefixText = cfg.token_prefix ? `token ${cfg.token_prefix}… · ` : "";
    statusEl.textContent = `${prefixText}${cfg.synced_count || 0} synced books · ${syncText}`;
  } catch (e) {
    statusEl.textContent = e.message;
  }
}

$("#kobo-shelf-type").onchange = () => {
  renderKoboShelfSelect($("#kobo-shelf-type").value, koboConfigState?.shelf_id ?? null);
};

$("#kobo-gen-btn").onclick = async () => {
  if (koboConfigState?.configured) {
    const ok = await confirmDialog("Rotate Kobo sync URL?", "Your previous Kobo sync URL will stop working immediately.", "Rotate");
    if (!ok) return;
  }
  try {
    const out = await api("/api/kobo/token", { method: "POST" });
    const shown = $("#kobo-token-shown");
    shown.hidden = false;
    shown.innerHTML = `
      <div><strong>Sync URL (shown once — copy now):</strong> <code>${esc(out.api_endpoint)}</code></div>
      <div>Paste into <code>.kobo/Kobo/Kobo eReader.conf</code>:</div>
      <pre><code>${esc(out.conf_snippet)}</code></pre>
      <div class="au-actions"><button type="button" class="btn-ghost" id="kobo-copy-btn">Copy snippet</button></div>
    `;
    const copyBtn = shown.querySelector("#kobo-copy-btn");
    if (copyBtn) {
      copyBtn.onclick = async () => {
        try {
          await navigator.clipboard.writeText(out.conf_snippet || out.api_endpoint);
          toast("Kobo config copied", "ok");
        } catch {
          toast("Copy failed — select and copy manually", "err");
        }
      };
    }
    await loadKoboConfig();
  } catch (err) { adminFail(err); }
};

$("#kobo-revoke-btn").onclick = async () => {
  const ok = await confirmDialog("Revoke Kobo sync?", "Your Kobo device will no longer sync with Bookplate.", "Revoke");
  if (!ok) return;
  try {
    await api("/api/kobo/token", { method: "DELETE" });
    $("#kobo-token-shown").hidden = true;
    $("#kobo-token-shown").innerHTML = "";
    await loadKoboConfig();
    toast("Kobo sync revoked", "ok");
  } catch (err) { adminFail(err); }
};

$("#kobo-config-form").onsubmit = async (e) => {
  e.preventDefault();
  const shelfType = $("#kobo-shelf-type").value;
  const rawShelfId = $("#kobo-shelf-id").value;
  const shelfId = (shelfType === "collection" || shelfType === "smart_shelf") && rawShelfId
    ? Number(rawShelfId)
    : null;
  if ((shelfType === "collection" || shelfType === "smart_shelf") && !shelfId) {
    return adminError(`Select a ${shelfType === "collection" ? "collection" : "smart shelf"} first.`);
  }
  try {
    await api("/api/kobo/config", {
      method: "PUT",
      json: {
        enabled: $("#kobo-enabled").checked,
        shelf_type: shelfType,
        shelf_id: shelfId,
        kepub_enabled: $("#kobo-kepub").checked,
      },
    });
    adminError("");
    await loadKoboConfig();
    toast("Kobo settings saved", "ok");
  } catch (err) { adminFail(err); }
};

/* ----- users tab ----- */
let adminUsersSeq = 0;
async function loadAdminUsers() {
  const seq = ++adminUsersSeq;  // stale-response guard: rapid tab switches / reloads
  const box = $("#admin-user-list");
  box.innerHTML = "";
  let users;
  try { users = await api("/api/admin/users"); } catch (e) { return adminFail(e); }
  if (seq !== adminUsersSeq) return;  // a newer load superseded this one
  for (const u of users) {
    const row = document.createElement("div");
    row.className = "admin-row";
    row.innerHTML = `
      <div class="au-email">${esc(u.username)} <span class="result-sub">${u.email ? esc(u.email) : "no email"}</span></div>
      <span class="badge">${esc(u.role)}</span>
      ${u.kindle_count ? `<span class="badge">${u.kindle_count} kindle</span>` : ""}
      ${u.sso_linked ? '<span class="badge">SSO</span>' : ""}
      <span class="badge ${u.status === "active" ? "" : u.status === "disabled" ? "badge-danger" : "badge-warn"}">${esc(u.status)}</span>
      <span class="result-sub">${u.books} books</span>
      <span class="au-actions"></span>`;
    const acts = row.querySelector(".au-actions");
    const act = (label, fn, cls = "btn-ghost") => {
      const b = document.createElement("button");
      b.type = "button"; b.className = cls; b.textContent = label;
      b.onclick = async () => {
        try { await fn(); loadAdminUsers(); } catch (e) { adminFail(e); }
      };
      acts.appendChild(b);
    };
    act("Edit email", async () => {
      const em = await promptDialog(`Email for ${u.username} (blank to clear)`, u.email || "");
      if (em !== null) {
        await api(`/api/admin/users/${u.id}/email`, { method: "PUT", json: { email: em } });
        if (u.id === me_id) refreshMe();
      }
    });
    if (u.status === "pending") act("Approve", () => api(`/api/admin/users/${u.id}/approve`, { method: "POST" }));
    if (u.status === "disabled") act("Enable", () => api(`/api/admin/users/${u.id}/enable`, { method: "POST" }));
    if (u.status === "active" && u.id !== me_id) {
      act(u.role === "admin" ? "Demote" : "Make admin", () =>
        api(`/api/admin/users/${u.id}/set-role`, { method: "POST", json: { role: u.role === "admin" ? "user" : "admin" } }));
      act("Disable", () => api(`/api/admin/users/${u.id}/disable`, { method: "POST" }));
      act(u.has_password ? "Reset PW" : "Set PW", async () => {
        const pw = await promptDialog(`New password for ${u.username} (min 6 chars)`);
        if (pw) await api(`/api/admin/users/${u.id}/reset-password`, { method: "POST", json: { password: pw } });
      });
    }
    if (u.sso_linked && u.id !== me_id) {
      act("Unlink SSO", async () => {
        const msg = u.has_password
          ? "Remove this user's Pocket ID link so it can be linked elsewhere."
          : "This account has no local password — unlinking SSO will prevent sign-in until a password is set or SSO is linked again.";
        if (await confirmDialog(`Unlink SSO from ${u.username}?`, msg, "Unlink")) {
          await api(`/api/admin/users/${u.id}/oidc`, { method: "DELETE" });
        }
      });
    }
    box.appendChild(row);
  }
}
// me_id declared near top of state variables so TDZ ordering is safe

$("#admin-user-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    await api("/api/admin/users", { method: "POST", json: {
      username: $("#nu-user").value, email: $("#nu-email").value.trim(), password: $("#nu-pass").value, role: $("#nu-role").value } });
    $("#nu-user").value = ""; $("#nu-email").value = ""; $("#nu-pass").value = "";
    loadAdminUsers();
  } catch (err) { adminFail(err); }
};

/* ----- settings tab ----- */
const SECRET_FIELDS = {
  "ai.api_key": "#set-ai-key",
  "tts.api_key": "#set-tts-key",
  "hardcover.api_key": "#set-hardcover-key",
  "kindle.smtp_password": "#set-kindle-password",
  "oidc.client_secret": "#set-oidc-client-secret",
};
const clearFlags = new Set();
document.querySelectorAll("[data-clear]").forEach((b) => {
  b.onclick = () => { clearFlags.add(b.dataset.clear); $(SECRET_FIELDS[b.dataset.clear]).value = ""; b.textContent = "cleared on save"; };
});
function updateOidcCallbackUrl() {
  const pub = $("#set-oidc-public-url").value.trim().replace(/\/+$/, "");
  $("#oidc-callback-url").value = `${pub || location.origin}/api/auth/oidc/callback`;
}
$("#set-oidc-public-url").addEventListener("input", updateOidcCallbackUrl);
$("#oidc-copy-cb").onclick = async () => {
  try {
    await navigator.clipboard.writeText($("#oidc-callback-url").value);
    $("#oidc-copy-cb").textContent = "Copied";
    setTimeout(() => { $("#oidc-copy-cb").textContent = "Copy callback"; }, 1500);
  } catch { $("#oidc-callback-url").select(); }
};
$("#oidc-test-btn").onclick = async () => {
  const resEl = $("#oidc-test-result");
  resEl.textContent = "Testing…";
  $("#oidc-test-btn").disabled = true;
  try {
    const out = await api("/api/admin/oidc/test", { method: "POST", json: { issuer: $("#set-oidc-issuer").value.trim() } });
    resEl.textContent = `OK — ${out.issuer} (${out.jwks_keys} key${out.jwks_keys === 1 ? "" : "s"})`;
  } catch (e) {
    resEl.textContent = `Failed: ${e.message}`;
  }
  $("#oidc-test-btn").disabled = false;
};

$("#libgen-test-btn").onclick = async () => {
  const resEl = $("#libgen-test-result");
  resEl.textContent = "Testing mirrors…";
  $("#libgen-test-btn").disabled = true;
  try {
    const out = await api("/api/admin/sources/libgen/test", {
      method: "POST",
      json: { mirrors: $("#set-libgen-mirrors").value.trim() },
    });
    const rows = out.results || [];
    const ok = rows.filter((r) => r.ok);
    const parts = rows.map((r) => {
      let host = r.mirror;
      try { host = new URL(r.mirror).host; } catch {}
      return r.ok ? `${host} OK (${r.latency_ms}ms)` : `${host} FAIL (${r.error || r.status || "err"})`;
    });
    resEl.textContent = `${ok.length}/${rows.length} healthy — ${parts.join(" · ")}`;
  } catch (e) {
    resEl.textContent = `Failed: ${e.message}`;
  }
  $("#libgen-test-btn").disabled = false;
};

let settingsLoaded = false;
async function loadAdminSettings() {
  let s;
  try { s = await api("/api/admin/settings"); }
  catch (e) {
    settingsLoaded = false;
    $("#settings-save").disabled = true;  // a blank form must not wipe stored values
    return adminFail(e);
  }
  settingsLoaded = true;
  $("#settings-save").disabled = false;
  $("#set-libgen-enabled").checked = s["libgen.enabled"] !== "0";
  $("#set-libgen-mirrors").value = s["libgen.mirrors"] || "";
  $("#libgen-test-result").textContent = "";
  $("#set-ai-base").value = s["ai.base_url"] || "";
  $("#set-ai-model").value = s["ai.model"] || "";
  $("#set-tts-enabled").checked = s["tts.enabled"] === "1";
  $("#set-tts-base").value = s["tts.base_url"] || "";
  $("#set-tts-model").value = s["tts.model"] || "";
  $("#set-tts-voice").value = s["tts.voice"] || "";
  $("#set-kindle-from").value = s["kindle.from"] || "";
  $("#set-kindle-host").value = s["kindle.smtp_host"] || "";
  $("#set-kindle-port").value = s["kindle.smtp_port"] || "";
  $("#set-kindle-user").value = s["kindle.smtp_user"] || "";
  $("#set-kindle-security").value = s["kindle.smtp_security"] || "starttls";
  $("#set-registration").value = s.registration || "approval";
  $("#set-ai-enabled").checked = s["ai.enabled"] !== "0";
  $("#set-oidc-enabled").checked = s["oidc.enabled"] === "1";
  $("#set-oidc-name").value = s["oidc.display_name"] || "Pocket ID";
  $("#set-oidc-issuer").value = s["oidc.issuer"] || "";
  $("#set-oidc-client-id").value = s["oidc.client_id"] || "";
  $("#set-oidc-public-url").value = s["oidc.public_url"] || "";
  $("#set-oidc-scopes").value = s["oidc.scopes"] || "openid profile email groups";
  $("#set-oidc-provision").value = s["oidc.provision_mode"] || "auto";
  $("#set-oidc-autolink").value = s["oidc.auto_link"] || "off";
  $("#set-oidc-allowed-group").value = s["oidc.allowed_group"] || "";
  $("#set-oidc-admin-group").value = s["oidc.admin_group"] || "";
  $("#set-oidc-disable-local").checked = s["oidc.disable_local_login"] === "1";
  $("#set-ingest-enabled").checked = s["ingest.enabled"] === "1";
  $("#oidc-test-result").textContent = "";
  updateOidcCallbackUrl();
  loadAdminAudit();
  loadAdminBroadcasts();
  loadAdminFonts();
  for (const [key, sel] of Object.entries(SECRET_FIELDS)) {
    const v = s[key];
    $(sel).placeholder = v?.set ? `saved (…${v.hint.slice(-4)}) — type to replace` : sel.includes("tts") ? "API key (optional if AI key set)"
      : sel.includes("hardcover") ? "API key (Bearer token)"
      : sel.includes("kindle") ? "SMTP password"
      : sel.includes("oidc") ? "client secret (optional for public PKCE clients)" : "API key";
    $(sel).value = "";
  }
  clearFlags.clear();
  document.querySelectorAll("[data-clear]").forEach((b) => { b.textContent = "clear"; });
}

$("#admin-settings-form").onsubmit = async (e) => {
  e.preventDefault();
  if (!settingsLoaded) return adminFail(new Error("settings not loaded — nothing to save"));
  const values = {
    "libgen.enabled": $("#set-libgen-enabled").checked ? "1" : "0",
    "libgen.mirrors": $("#set-libgen-mirrors").value.trim(),
    "ai.base_url": $("#set-ai-base").value.trim(),
    "ai.model": $("#set-ai-model").value.trim(),
    "tts.enabled": $("#set-tts-enabled").checked ? "1" : "0",
    "tts.base_url": $("#set-tts-base").value.trim(),
    "tts.model": $("#set-tts-model").value.trim() || "tts-1",
    "tts.voice": $("#set-tts-voice").value.trim() || "alloy",
    "kindle.from": $("#set-kindle-from").value.trim(),
    "kindle.smtp_host": $("#set-kindle-host").value.trim(),
    "kindle.smtp_port": $("#set-kindle-port").value.trim(),
    "kindle.smtp_security": $("#set-kindle-security").value,
    "kindle.smtp_user": $("#set-kindle-user").value.trim(),
    "ai.enabled": $("#set-ai-enabled").checked ? "1" : "0",
    "oidc.enabled": $("#set-oidc-enabled").checked ? "1" : "0",
    "oidc.display_name": $("#set-oidc-name").value.trim() || "Pocket ID",
    "oidc.issuer": $("#set-oidc-issuer").value.trim(),
    "oidc.client_id": $("#set-oidc-client-id").value.trim(),
    "oidc.public_url": $("#set-oidc-public-url").value.trim(),
    "oidc.scopes": $("#set-oidc-scopes").value.trim() || "openid profile email groups",
    "oidc.provision_mode": $("#set-oidc-provision").value,
    "oidc.auto_link": $("#set-oidc-autolink").value,
    "oidc.allowed_group": $("#set-oidc-allowed-group").value.trim(),
    "oidc.admin_group": $("#set-oidc-admin-group").value.trim(),
    "oidc.disable_local_login": $("#set-oidc-disable-local").checked ? "1" : "0",
    "ingest.enabled": $("#set-ingest-enabled").checked ? "1" : "0",
    registration: $("#set-registration").value,
  };
  for (const [key, sel] of Object.entries(SECRET_FIELDS)) {
    const v = $(sel).value.trim();           // pasted keys often carry trailing ws
    if (v) values[key] = v;                 // typed replacement
    else if (clearFlags.has(key)) values[key] = "";  // explicit clear -> empty value
    // else: leave untouched
  }
  try {
    await api("/api/admin/settings", { method: "PUT", json: { values } });
    loadAdminSettings();
    refreshMe();  // refreshMe re-gates Kindle buttons (smtp_ready changed) without leaving Settings
    const btn = $("#settings-save");
    if (btn) {
      btn.textContent = "Saved ✓";
      clearTimeout(btn._savedTimer);
      btn._savedTimer = setTimeout(() => { btn.textContent = "Save settings"; }, 1500);
    }
  }
  catch (err) { adminFail(err); }
};

async function loadAdminFonts() {
  const box = $("#admin-fonts-list");
  if (!box) return;
  box.innerHTML = "";
  let fonts;
  try { fonts = await api("/api/fonts"); }
  catch (e) { box.textContent = e.message; return; }
  if (!fonts.length) { box.textContent = "No custom fonts uploaded yet."; return; }
  for (const f of fonts) {
    const row = document.createElement("div");
    row.className = "admin-grid";
    row.innerHTML = `<div class="au-email">${esc(f.family)} <span class="result-sub">(${esc(f.filename)})</span></div>` +
      `<span class="badge">${esc((f.ext || "").toUpperCase())}</span>` +
      `<span class="result-sub g-size">${fmtBytes(f.size || 0)}</span>` +
      `<span class="au-actions"></span>`;
    const del = document.createElement("button");
    del.type = "button";
    del.className = "btn-ghost";
    del.textContent = "Delete";
    del.onclick = async () => {
      del.disabled = true;
      try {
        await api(`/api/admin/fonts/${encodeURIComponent(f.filename)}`, { method: "DELETE" });
        loadAdminFonts();
      } catch (e) {
        adminFail(e);
        del.disabled = false;
      }
    };
    row.querySelector(".au-actions").append(del);
    box.append(row);
  }
}

$("#admin-font-upload-btn")?.addEventListener("click", async () => {
  const input = $("#admin-font-file");
  const status = $("#admin-font-status");
  const file = input?.files?.[0];
  if (!file) { if (status) status.textContent = "Choose a .woff2, .ttf, or .otf file first."; return; }
  const btn = $("#admin-font-upload-btn");
  btn.disabled = true;
  if (status) status.textContent = "Uploading…";
  try {
    const fd = new FormData();
    fd.append("file", file);
    const r = await fetch("/api/admin/fonts", {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-Requested-With": "fetch" },
      body: fd,
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || r.statusText);
    input.value = "";
    if (status) status.textContent = `Uploaded ${body.family || body.filename}`;
    loadAdminFonts();
  } catch (e) {
    if (status) status.textContent = `Upload failed: ${e.message}`;
  } finally {
    btn.disabled = false;
  }
});

/* ----- z-library tab ----- */
async function loadAdminZlib() {
  loadZlibAccounts();
  loadZlibUsage();
  api("/api/admin/zlib/limits").then((l) => {
    $("#zlib-admin-quota").textContent = quotaText(l);
  }).catch((e) => { $("#zlib-admin-quota").textContent = e.message; });
  await loadZlibHistory();
  loadZlibLibrary();
  loadZlibBooklists();
}

async function loadZlibAccounts() {
  const box = $("#zlib-accounts");
  box.innerHTML = "";
  let accs;
  try { accs = await api("/api/admin/zlib/accounts"); } catch (e) { box.textContent = e.message; return; }
  if (!accs.length) { box.textContent = "No accounts yet — add one below."; return; }
  const head = document.createElement("div");
  head.className = "admin-grid admin-grid-head";
  head.innerHTML = `<div>Account</div><div>Status</div><div class="g-size">Daily quota</div><div></div>`;
  box.appendChild(head);
  for (const a of accs) {
    const row = document.createElement("div");
    row.className = "admin-grid";
    const quota = a.daily_remaining == null ? "quota unknown — Verify to probe"
      : `${a.daily_remaining}/${a.daily_allowed ?? "?"} left${a.reset_at ? ` · resets ${a.reset_at.slice(5, 16)} UTC` : ""}`;
    row.innerHTML = `
      <div class="au-email" title="${esc(a.email)}">${esc(a.label || a.email_masked)}${a.label ? ` <span class="result-sub">(${esc(a.email_masked)})</span>` : ""}</div>
      <span class="badge">${a.enabled ? "active" : "paused"}</span>
      <span class="result-sub g-size">${esc(quota)}${a.last_error ? ` · ⚠ ${esc(a.last_error.slice(0, 80))}` : ""}</span>
      <span class="au-actions"></span>`;
    const actions = row.querySelector(".au-actions");
    const btn = (label, fn, cls = "btn-ghost") => {
      const b = document.createElement("button");
      b.type = "button"; b.className = cls; b.textContent = label;
      b.onclick = async () => { b.disabled = true; try { await fn(); } catch (e) { adminFail(e); } loadZlibAccounts(); };
      actions.appendChild(b);
    };
    btn("Verify", () => api(`/api/admin/zlib/accounts/${a.id}/verify`, { method: "POST" }));
    btn(a.enabled ? "Pause" : "Resume", () =>
      api(`/api/admin/zlib/accounts/${a.id}`, { method: "PATCH", json: { enabled: !a.enabled } }));
    btn("Delete", async () => {
      if (!(await confirmDialog("Remove Z-Library account", `Remove ${a.label || a.email_masked} from the pool?`))) return;
      await api(`/api/admin/zlib/accounts/${a.id}`, { method: "DELETE" });
    });
    box.appendChild(row);
  }
}

$("#zlib-account-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    await api("/api/admin/zlib/accounts", { method: "POST", json: {
      label: $("#za-label").value.trim(), email: $("#za-email").value.trim(),
      password: $("#za-pass").value, domain: $("#za-domain").value.trim() } });
    $("#za-pass").value = "";
    adminError("");
    loadZlibAccounts(); loadZlibUsage();
  } catch (err) { adminFail(err); }
};

async function loadZlibUsage() {
  const box = $("#zlib-usage");
  box.innerHTML = "";
  let rows;
  try { rows = await api("/api/admin/zlib/usage?limit=30"); } catch (e) { box.textContent = e.message; return; }
  if (!rows.length) { box.textContent = "No usage recorded yet."; return; }
  for (const r of rows) {
    const row = document.createElement("div");
    row.className = "admin-row";
    const cap = r.daily_remaining != null ? ` (${r.daily_remaining}/${r.daily_allowed ?? "?"} left)` : "";
    row.innerHTML = `<span class="result-sub">${esc(r.ts)}</span>
      <span class="badge">${esc(r.event)}</span>
      <span class="result-sub">${esc(r.account || "pool")}${esc(cap)}${r.detail ? " — " + esc(r.detail) : ""}</span>`;
    box.appendChild(row);
  }
}
$("#zh-prev").onclick = () => { if (zhPage > 1) { zhPage--; loadZlibHistory(); } };
$("#zh-next").onclick = () => { if (zhPage < zhTotal) { zhPage++; loadZlibHistory(); } };

const bookRow = (b, queueLabel) => {
  const row = document.createElement("div");
  row.className = "admin-grid";
  row.innerHTML = `
    <div class="au-email" title="${esc(b.name || String(b.id))}">${esc(b.name || b.id)}</div>
    <span class="badge">${esc((b.extension || "").toUpperCase())}</span>
    <span class="result-sub g-size">${esc(b.size || "")}${b.year ? " · " + esc(b.year) : ""}</span>
    <span class="au-actions"></span>`;
  if (queueLabel) {
    const btn = document.createElement("button");
    btn.type = "button"; btn.className = "btn-primary"; btn.textContent = queueLabel;
    btn.onclick = async () => {
      btn.disabled = true; btn.textContent = "Queued ✓";
      try {
        await api("/api/zlib/queue", { method: "POST", json: {
          id: String(b.id), name: b.name || "", authors: b.authors || "",
          cover: b.cover || "", extension: b.extension || "", size: String(b.size || "") } });
        refreshQueue();
      } catch (e) { btn.disabled = false; btn.textContent = queueLabel; adminFail(e); }
    };
    row.querySelector(".au-actions").appendChild(btn);
  }
  return row;
};

async function loadZlibHistory() {
  const box = $("#zlib-history");
  box.innerHTML = "";
  let h;
  try { h = await api(`/api/admin/zlib/history?page=${zhPage}`); } catch (e) {
    box.textContent = e.message; return;
  }
  zhPage = h.page; zhTotal = h.total_pages || 1;
  $("#zh-page").textContent = `page ${zhPage} / ${zhTotal}`;
  for (const b of h.items) box.appendChild(bookRow(b, "Download"));
  if (!h.items.length) box.textContent = "No download history.";
}

async function loadZlibLibrary() {
  const box = $("#zlib-library");
  box.innerHTML = "";
  let lib;
  try { lib = await api("/api/admin/zlib/library"); } catch (e) { box.textContent = e.message; return; }
  if (!lib.available) { box.textContent = "Not available via API — tracked upstream (heartleo/zlib)."; return; }
  for (const b of lib.items) box.appendChild(bookRow(b, "Download"));
  if (!lib.items.length) box.textContent = "No saved books in the z-lib account.";
}

async function loadZlibBooklists() {
  const box = $("#zlib-booklists");
  box.innerHTML = "";
  let bl;
  try { bl = await api("/api/admin/zlib/booklists"); } catch (e) { box.textContent = e.message; return; }
  if (!bl.available) { box.textContent = "Not available via API — tracked upstream (heartleo/zlib)."; return; }
  for (const b of bl.items) box.appendChild(bookRow(b, ""));
}

/* ---------- Phase 4: Reading goals, Trash, Admin Maintenance & Audit ---------- */
let lastGoals = { yearly_books: 0, daily_minutes: 0 };

async function loadGoals() {
  const sec = $("#home-goals"), bars = $("#goals-bars");
  if (!sec || !bars) return;
  let g;
  try { g = await api("/api/goals"); } catch { sec.hidden = true; return; }
  lastGoals = g;
  sec.hidden = false;
  bars.textContent = "";
  const items = [];
  if (g.yearly_books > 0) {
    items.push({ label: "Books this year", done: g.finished_year || 0, target: g.yearly_books, pct: g.yearly_pct, unit: "" });
  }
  if (g.daily_minutes > 0) {
    items.push({ label: "Minutes today", done: g.minutes_today || 0, target: g.daily_minutes, pct: g.daily_pct, unit: " min" });
  }
  if (!items.length) {
    const p = document.createElement("div");
    p.className = "result-sub";
    p.textContent = "No targets set yet — click Edit goals to track yearly books or daily minutes.";
    bars.append(p);
    return;
  }
  for (const it of items) {
    const pct = it.pct ?? Math.min(100, Math.round((it.done / Math.max(1, it.target)) * 100));
    const row = document.createElement("div");
    row.className = "goal-row";
    const lbl = document.createElement("div");
    lbl.className = "goal-label";
    const left = document.createElement("span");
    left.textContent = it.label;
    const right = document.createElement("span");
    right.textContent = `${it.done} / ${it.target}${it.unit} (${pct}%)`;
    lbl.append(left, right);
    const track = document.createElement("div");
    track.className = "goal-track";
    const fill = document.createElement("div");
    fill.className = "goal-fill";
    fill.style.width = `${pct}%`;
    track.append(fill);
    row.append(lbl, track);
    bars.append(row);
  }
}

$("#goals-edit-btn")?.addEventListener("click", () => {
  $("#goal-books-year").value = String(lastGoals.yearly_books || 0);
  $("#goal-daily-minutes").value = String(lastGoals.daily_minutes || 0);
  $("#goals-error").textContent = "";
  $("#goals-dialog").showModal();
});

$("#goals-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  $("#goals-error").textContent = "";
  try {
    await api("/api/goals", {
      method: "PUT",
      json: {
        yearly_books: parseInt($("#goal-books-year").value || "0", 10) || 0,
        daily_minutes: parseInt($("#goal-daily-minutes").value || "0", 10) || 0,
      },
    });
    $("#goals-dialog").close();
    toast("Reading goals saved", "ok");
    loadGoals();
  } catch (err) {
    $("#goals-error").textContent = err.message;
  }
});

async function refreshTrashList() {
  const box = $("#trash-list"), empty = $("#trash-empty-state"), emptyBtn = $("#trash-empty-btn");
  if (!box) return;
  box.textContent = "";
  let rows = [];
  try { rows = await api("/api/trash"); } catch (e) { box.textContent = e.message; return; }
  empty.hidden = rows.length > 0;
  emptyBtn.hidden = rows.length === 0;
  for (const b of rows) {
    const row = document.createElement("div");
    row.className = "admin-row";
    const info = document.createElement("div");
    info.className = "au-email";
    const title = document.createElement("div");
    title.className = "au-title";
    title.textContent = b.title || "(untitled)";
    const sub = document.createElement("div");
    sub.className = "result-sub";
    sub.textContent = [b.authors, (b.ext || "").toUpperCase(), b.deleted_at ? `Deleted ${b.deleted_at}` : ""].filter(Boolean).join(" · ");
    info.append(title, sub);
    const acts = document.createElement("div");
    acts.className = "au-actions";
    const restoreBtn = document.createElement("button");
    restoreBtn.type = "button"; restoreBtn.className = "btn-ghost"; restoreBtn.textContent = "Restore";
    restoreBtn.onclick = async () => {
      try {
        await api(`/api/trash/${b.id}/restore`, { method: "POST" });
        toast(`Restored "${b.title}"`, "ok");
        await refreshTrashList();
        rerenderView();
      } catch (e) { toast(e.message, "error"); }
    };
    const purgeBtn = document.createElement("button");
    purgeBtn.type = "button"; purgeBtn.className = "btn-danger"; purgeBtn.textContent = "Delete forever";
    purgeBtn.onclick = async () => {
      if (!(await confirmDialog("Delete permanently", `Permanently delete "${b.title}"?`))) return;
      try {
        await api(`/api/trash/${b.id}`, { method: "DELETE" });
        await refreshTrashList();
        rerenderView();
      } catch (e) { toast(e.message, "error"); }
    };
    acts.append(restoreBtn, purgeBtn);
    row.append(info, acts);
    box.append(row);
  }
}

$("#nav-trash")?.addEventListener("click", async () => {
  setDrawer(false);
  $("#trash-dialog").showModal();
  await refreshTrashList();
});
$("#trash-close")?.addEventListener("click", () => $("#trash-dialog").close());
$("#trash-empty-btn")?.addEventListener("click", async () => {
  if (!(await confirmDialog("Empty trash", "Permanently remove all trashed books?", "Empty trash"))) return;
  try {
    const out = await api("/api/trash/empty", { method: "POST" });
    toast(`Removed ${out.purged} book${out.purged === 1 ? "" : "s"}`, "ok");
    await refreshTrashList();
    rerenderView();
  } catch (e) { toast(e.message, "error"); }
});

async function runAdminGc(dryRun) {
  const outEl = $("#admin-gc-result");
  try {
    const r = await api(`/api/admin/gc?dry_run=${dryRun ? "true" : "false"}`, { method: "POST" });
    if (outEl) {
      outEl.textContent = r.dry_run
        ? `Scan: ${r.orphan_count} orphan file(s) (${fmtBytes(r.reclaimed_bytes) || "0 kB"}).`
        : `Cleaned ${r.orphan_count} orphan file(s), freed ${fmtBytes(r.reclaimed_bytes) || "0 kB"}.`;
    }
    if (!dryRun) loadAdminAudit();
  } catch (e) { adminFail(e); }
}

$("#admin-gc-scan")?.addEventListener("click", () => runAdminGc(true));
$("#admin-gc-run")?.addEventListener("click", async () => {
  if (!(await confirmDialog("Clean orphan files", "Delete unreferenced files from storage?", "Clean"))) return;
  runAdminGc(false);
});

async function loadAdminAudit() {
  const box = $("#admin-audit-list");
  if (!box) return;
  box.textContent = "";
  let rows = [];
  try { rows = await api("/api/admin/audit?limit=30"); } catch { return; }
  if (!rows.length) {
    box.textContent = "No audit events recorded yet.";
    return;
  }
  for (const r of rows) {
    const row = document.createElement("div");
    row.className = "admin-row";
    const main = document.createElement("div");
    main.className = "au-email";
    const line = document.createElement("div");
    line.className = "au-title";
    line.textContent = [r.action, r.target].filter(Boolean).join(" · ");
    const sub = document.createElement("div");
    sub.className = "result-sub";
    sub.textContent = [r.actor_name || "system", r.ts, r.detail].filter(Boolean).join(" · ");
    main.append(line, sub);
    row.append(main);
    box.append(row);
  }
}

async function loadAdminBroadcasts() {
  const box = $("#admin-broadcast-list");
  if (!box) return;
  box.textContent = "";
  let rows = [];
  try { rows = await api("/api/admin/broadcasts?limit=20"); } catch { return; }
  if (!rows.length) {
    box.textContent = "No email broadcasts yet.";
    return;
  }
  for (const r of rows) {
    const row = document.createElement("div");
    row.className = "admin-row";
    const main = document.createElement("div");
    main.className = "au-email";
    const line = document.createElement("div");
    line.className = "au-title";
    line.textContent = `${r.book_title || "Book"} (${(r.book_ext || "").toUpperCase()})`;
    const sub = document.createElement("div");
    sub.className = "result-sub";
    sub.textContent = [r.target, `${r.sent_count}/${r.total_count} sent`, r.failed_count ? `${r.failed_count} failed` : "", r.created_at].filter(Boolean).join(" · ");
    main.append(line, sub);
    const st = document.createElement("span");
    st.className = `badge ${r.status === "done" ? "badge-ok" : r.status === "failed" ? "badge-danger" : "badge-warn"}`;
    st.textContent = r.status;
    const btn = document.createElement("button");
    btn.type = "button"; btn.className = "btn-ghost"; btn.textContent = "Details";
    btn.onclick = () => openBroadcastReport(r.id);
    row.append(main, st, btn);
    box.append(row);
  }
}
