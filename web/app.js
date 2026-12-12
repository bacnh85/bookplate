/* Shelf frontend — vanilla JS, no build step. */
const $ = (s) => document.querySelector(s);
const token = () => localStorage.getItem("token");

async function api(path, opts = {}) {
  const headers = opts.headers || {};
  if (token()) headers.Authorization = `Bearer ${token()}`;
  if (opts.json) { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); }
  const r = await fetch(path, { ...opts, headers });
  if (r.status === 401 && !path.startsWith("/api/auth")) { logout(); throw new Error("signed out"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) { const err = new Error(data.detail || r.statusText); err.status = r.status; throw err; }
  return data;
}

async function logout() {
  try { await fetch("/api/auth/logout", { method: "POST" }); } catch { /* best-effort */ }
  localStorage.removeItem("token");
  location.reload();
}

/* ---------- xhr helper (fetch can't report upload/download progress) ---------- */
function xhr(method, path, { body, responseType, onProgress, uploadProgress } = {}) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open(method, path);
    if (token()) x.setRequestHeader("Authorization", `Bearer ${token()}`);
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

const fmtBytes = (n) => n == null ? "" : n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB`
  : n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB` : `${Math.round(n / 1e3)} kB`;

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
let me_sources = { zlib: false, annas: false, zlib_domain: "", annas_base: "" };
let me_devices = [], me_role = "";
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
    const res = await api(fn, {
      method: "POST",
      json: { username: $("#auth-user").value, password: $("#auth-pass").value },
    });
    if (res.status === "pending") {  // registered, awaiting approval — no token yet
      $("#auth-ok").hidden = false;
      $("#auth-submit").disabled = false;  // else the form locks until a reload
      return;
    }
    localStorage.setItem("token", res.token);
    boot();
  } catch (err) { $("#auth-error").textContent = err.message; }
  $("#auth-submit").disabled = false;
};

/* ---------- shelf ---------- */
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

/* ---------- library views (All / format filter / collection) ---------- */
let shelfFilter = null;  // null = All; "books" | "pdf" | "cbz"
const EXT_GROUPS = { all: null, books: ["epub", "mobi", "azw", "azw3", "prc", "fb2"], pdf: ["pdf"], cbz: ["cbz"] };
const FILTER_NAMES = { all: "All", books: "Books", pdf: "PDFs", cbz: "Comics" };
const STATUS_NAMES = { want: "Want to read", reading: "Reading", read: "Read", dnf: "Did not finish" };
let metaFilter = null;  // null = any; "want" | "reading" | "read" | "dnf" | "rated"

const adopted = new Set();  // legacy localStorage progress already offered to the server

function bookTile(b) {
  const el = document.createElement("article");
  el.className = "tile";
  let pct = b.progress_pct;
  if (pct == null) {  // pre-upgrade progress lived in this browser — show + adopt it
    pct = parseInt(localStorage.getItem(`progress-${b.id}-pct`), 10) || null;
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
  const stars = b.rating ? `<span class="tile-rating" title="${b.rating}/5">${"★".repeat(b.rating)}</span>` : "";
  const rowText = `<div class="tile-text" title="${esc(b.title)}"><span class="tile-title">${esc(b.title)}</span><span class="tile-author">${esc(b.authors || "")}</span></div>`;
  el.innerHTML = `
    <div class="cover" title="${esc(b.title)}">
      <div class="spine-title">${esc(b.title)}</div>
      ${b.cover_ext ? `<img loading="lazy" src="/api/books/${b.id}/cover?v=${b.cover_v ?? 0}" alt="" onerror="this.remove()">` : ""}
    </div>
    ${rowText}
    <div class="tile-meta">${glyph}${stars}${progress}
      <button class="tile-more" type="button" aria-haspopup="menu" aria-label="Actions — ${esc(b.title)}">⋯</button>
    </div>`;
  el.querySelector(".cover").onclick = () => openReader(b.id);
  el.querySelector(".tile-text").onclick = () => openReader(b.id);
  if (b.cover_color) el.querySelector(".cover").style.setProperty("--cover-c", b.cover_color);
  el.querySelector(".tile-more").onclick = (e) => { e.stopPropagation(); openMenu(bookMenuItems(b), e.currentTarget); };
  return el;
}

function fillTiles(box, books) {
  box.innerHTML = "";
  for (const b of books) box.append(bookTile(b));
}

async function loadShelf(q = "") {
  const books = await api(`/api/books?q=${encodeURIComponent(q)}`);
  let filtered = shelfFilter ? books.filter((b) => EXT_GROUPS[shelfFilter].includes(b.ext)) : books;
  if (metaFilter) filtered = filtered.filter((b) =>
    metaFilter === "rated" ? b.rating > 0 : b.status === metaFilter);
  sortBooks(filtered);
  $("#library-title").textContent = FILTER_NAMES[shelfFilter] || "All";
  $("#library-count").textContent = filtered.length ? `${filtered.length} item${filtered.length > 1 ? "s" : ""}` : "";
  $("#shelf-empty").innerHTML = q ? `No results for “${esc(q)}”.`
    : `Nothing here yet.<small>Add books, or use the Book Store to pull them from Z-Library.</small>`;
  $("#shelf-empty").hidden = !!filtered.length;
  fillTiles($("#grid"), filtered);
}

/* grid/list layout toggle — persisted, applies to the library grid only */
let shelfView = localStorage.getItem("shelfView") === "list" ? "list" : "grid";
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
const SORT_NAMES = { recent: "Recent", title: "Title", author: "Author" };
let shelfSort = localStorage.getItem("shelfSort");
if (!SORT_NAMES[shelfSort]) shelfSort = "recent";
function sortBooks(books) {
  const by = {  // recent = no-op: keep the backend's own order (library: created_at
                // desc; collections: added_at desc — re-sorting here would change it)
    title: (a, b) => (a.norm_title || a.title).localeCompare(b.norm_title || b.title),
    author: (a, b) => (a.authors || "").localeCompare(b.authors || ""),
  }[shelfSort];
  if (by) books.sort(by);
}
$("#sort-btn").onclick = (e) => openMenu(
  Object.keys(SORT_NAMES).map((key) => ({
    label: (shelfSort === key ? "✓ " : "") + SORT_NAMES[key],
    fn: () => {
      shelfSort = key;
      try { localStorage.setItem("shelfSort", shelfSort); } catch { /* blocked: session-only sort */ }
      rerenderView();
    },
  })), e.currentTarget);

/* status filter chips (client-side, same pattern as the format chips) */
function renderMetaChips() {
  const wrap = $("#meta-chips");
  wrap.innerHTML = "";
  for (const [key, label] of [["", "Any status"], ["want", "Want"], ["reading", "Reading"],
                              ["read", "Read"], ["dnf", "DNF"], ["rated", "Rated ★"],
                              ["series", "Series"]]) {
    if (key === "series") {
      const sep = document.createElement("span");
      sep.className = "chip-sep";
      wrap.append(sep);
    }
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip" + ((metaFilter || "") === key ? " active" : "");
    chip.textContent = label;
    chip.onclick = () => {
      metaFilter = key || null;
      $("#grid").hidden = key === "series";
      $("#series-groups").hidden = key !== "series";
      renderMetaChips();
      key === "series" ? loadSeriesGroups() : loadShelf($("#search").value);
    };
    wrap.append(chip);
  }
}

async function loadSeriesGroups() {
  let groups;
  try { groups = await api("/api/series"); } catch { return; }
  const box = $("#series-groups");
  box.innerHTML = "";
  $("#shelf-empty").hidden = !!groups.length;
  $("#shelf-empty").innerHTML = "No series on your shelf.<small>Series metadata is read on upload (calibre/EPUB3/ComicInfo) or editable per book via the ⋯ menu.</small>";
  for (const g of groups) {
    const sec = document.createElement("section");
    sec.className = "series-group";
    const nums = g.books.map((b) => b.series_index).filter((n) => n != null);
    const nextN = nums.length ? Math.floor(Math.max(...nums)) + 1 : 1;
    sec.innerHTML = `<h3>${esc(g.series)} <span class="result-sub">${g.count}</span></h3>`;
    const strip = document.createElement("div");
    strip.className = "strip";
    fillTiles(strip, g.books);
    sec.append(strip);
    box.append(sec);
  }
}

async function setStatus(b, status) {  // status null = clear
  await api(`/api/books/${b.id}/meta`, { method: "PUT", json: status ? { status } : { status: null, rating: null } });
  rerenderView();
}

async function rateBook(b) {
  const input = prompt(`Rate "${b.title}" (1–5, or 0 to clear):`, b.rating || "");
  if (input == null) return;
  const n = Math.max(0, Math.min(5, parseInt(input, 10) || 0));
  await api(`/api/books/${b.id}/meta`, { method: "PUT", json: { rating: n || null } });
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
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeMenu(); });

function bookMenuItems(b) {
  const items = [
    { label: "Read", fn: () => openReader(b.id) },
    { label: "Download", fn: () => downloadBook(null, b) },
  ];
  if (me_kindle && ["epub", "pdf"].includes(b.ext))
    items.push({ label: "Send to Kindle…", fn: () => sendToKindle(null, b) });
  if (b.own) items.push({ label: "Share…", fn: () => shareBook(b) });
  for (const [key, label] of Object.entries(STATUS_NAMES))
    if (b.status !== key) items.push({ label: `Mark as ${label}`, fn: () => setStatus(b, key) });
  if (b.status) items.push({ label: "Clear status", fn: () => setStatus(b, null) });
  items.push({ label: b.rating ? `Change rating (${b.rating}/5)…` : "Rate…", fn: () => rateBook(b) });
  items.push("sep", { label: "Export notes", fn: () => downloadNotes(b.id) });
  items.push("sep", { label: "Add to Collection…", fn: () => openCollectionDialog(b) });
  if (b.own) items.push("sep", { label: "Remove from shelf", danger: true, fn: async () => {
    if (!(await confirmDialog("Remove from shelf", `Remove "${b.title}" from your shelf?`))) return;
    await api(`/api/books/${b.id}`, { method: "DELETE" });
    rerenderView();
  } });
  return items;
}

let searchTimer;
$("#search").oninput = (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    shelfFilter = null;  // search spans the whole library
    show("library", null, true);  // keepDrawer: don't yank the drawer out from under typing fingers
  }, 250);
};

/* ---------- shelf download (streamed with progress) ---------- */
async function downloadBook(btn, b) {
  if (btn?.disabled) return;
  if (btn) { btn.disabled = true; }
  try {
    const blob = await xhr("GET", `/api/books/${b.id}/file?dl=1`, { responseType: "blob",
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
    alert(`Download failed: ${err.message}`);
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

/* ---------- share ---------- */
let shareBookId = null;
function shareBook(b) {
  shareBookId = b.id;
  $("#share-error").textContent = "";
  $("#share-user").value = "";
  $("#share-dialog").showModal();
}
$("#share-form").onsubmit = async (e) => {
  e.preventDefault();
  const btn = e.submitter || $("#share-form [type=submit]");
  btn.disabled = true;
  try {
    await api(`/api/books/${shareBookId}/share`, { method: "POST", json: { username: $("#share-user").value } });
    $("#share-dialog").close();
  } catch (err) { $("#share-error").textContent = err.message; }
  finally { btn.disabled = false; }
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
  if (!me_devices.length) { alert("Add a Kindle device first (Settings → Kindle devices)."); return; }
  if (btn) { btn.disabled = true; btn.textContent = "Sending…"; }
  if (await doKindleSend(b, me_devices[0], (m) => alert(`Send failed: ${m}`))) {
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

/* ---------- find (z-library / anna's archive) ---------- */
/* ---------- navigation ---------- */
let currentView = "home";
let currentCollectionId = null;
const VIEW_ELS = { home: "#home-view", store: "#store-view", library: "#library-view", admin: "#admin-view", docs: "#docs-view" };

function show(view, collectionId = null, keepDrawer = false) {
  if (!keepDrawer) setDrawer(false);
  currentView = view;
  if (collectionId != null) currentCollectionId = collectionId;
  const elKey = view === "collection" ? "library" : view;  // collection shares the library pane
  for (const [k, sel] of Object.entries(VIEW_ELS)) $(sel).hidden = k !== elKey;
  document.querySelectorAll(".side-link").forEach((b) => {
    const on = b.dataset.view === view
      && (view !== "library" || b.dataset.filter === (shelfFilter || "all"))
      && (view !== "collection" || +b.dataset.cid === currentCollectionId);
    b.classList.toggle("active", on);
  });
  $("#collection-actions").hidden = view !== "collection";
  $("#meta-chips").hidden = view !== "library";
  if (view === "library") renderMetaChips();
  if (view === "home") loadHome();
  else if (view === "store") showStore();
  else if (view === "library") loadShelf($("#search").value);
  else if (view === "collection") loadCollection();
  else if (view === "admin") setAdminTab(adminTab);
  else if (view === "docs") setDocsTab(docsTab);
}

function rerenderView() {
  if (currentView === "home") loadHome();
  else if (currentView === "library") loadShelf($("#search").value);
  else if (currentView === "collection") loadCollection();
}

document.querySelectorAll(".side-link[data-view]").forEach((b) => {
  b.onclick = () => {
    if (b.dataset.view === "library") shelfFilter = b.dataset.filter === "all" ? null : b.dataset.filter;
    show(b.dataset.view, b.dataset.cid ? +b.dataset.cid : null);
  };
});
$("#tab-settings").onclick = () => show("admin");

/* ---------- mobile drawer ---------- */
const sidebar = $(".sidebar"), scrim = $("#scrim"), menuBtn = $("#menu-btn");
function setDrawer(open) {
  sidebar.classList.toggle("open", open);
  scrim.hidden = !open;
  menuBtn.setAttribute("aria-expanded", String(open));
}
menuBtn.onclick = () => setDrawer(!sidebar.classList.contains("open"));
scrim.onclick = () => setDrawer(false);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") setDrawer(false); });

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
    btn.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01"/></svg>${esc(c.name)}`;
    btn.onclick = () => show("collection", c.id);
    box.append(btn);
  }
}

async function loadCollection() {
  try {
    const c = await api(`/api/collections/${currentCollectionId}`);
    const books = c.books.slice();
    sortBooks(books);
    $("#library-title").textContent = c.name;
    $("#library-count").textContent = c.books.length ? `${c.books.length} item${c.books.length > 1 ? "s" : ""}` : "";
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
  } catch (e) { alert(e.message); }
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
  } catch (e) { alert(e.message); }
};

$("#collection-delete").onclick = async () => {
  const c = collections.find((x) => x.id === currentCollectionId);
  if (!c) return;
  if (!(await confirmDialog("Delete collection", `Delete "${c.name}"? Books stay on your shelf.`, "Delete"))) return;
  try {
    await api(`/api/collections/${c.id}`, { method: "DELETE" });
    loadCollections();
    show("library");
  } catch (e) { alert(e.message); }
};

let collectBookId = null;

async function openCollectionDialog(b) {
  collectBookId = b.id;
  $("#collection-error").textContent = "";
  try {
    const cols = await api(`/api/collections?book_id=${b.id}`);
    const box = $("#collection-list");
    box.innerHTML = "";
    if (!cols.length) box.innerHTML = `<p class="result-sub">No collections yet — create one below.</p>`;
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
  } catch (e) { alert(e.message); }
}

$("#collection-close").onclick = () => $("#collection-dialog").close();
$("#collection-create-form").onsubmit = async (e) => {
  e.preventDefault();
  const name = $("#collection-new-name").value.trim();
  if (!name) return;
  const btn = e.submitter || $("#collection-create-form [type=submit]");
  btn.disabled = true;
  try {
    await api("/api/collections", { method: "POST", json: { name } });
    $("#collection-new-name").value = "";
    await loadCollections();
    if (collectBookId) openCollectionDialog({ id: collectBookId });  // re-render with the new collection
  } catch (e) { $("#collection-error").textContent = e.message; }
  finally { btn.disabled = false; }
};

/* rows carry `source: "annas"` from the annas search; absent = z-library.
   Quota lines are z-lib only — anna's archive has no quota endpoint. */
const rowSource = (r) => (r && r.source === "annas") ? "annas" : "zlib";
const SOURCES = {
  zlib: { search: "/api/zlib/search", queue: "/api/zlib/queue" },
  annas: { search: "/api/annas/search", queue: "/api/annas/queue" },
};
let findSource = "zlib";
function applySourceUI(s) {
  $("#src-zlib").classList.toggle("active", s === "zlib");
  $("#src-annas").classList.toggle("active", s === "annas");
  $("#zlib-search").placeholder = s === "annas" ? "Search Anna's Archive…" : "Search Z-Library…";
}
function setSource(s) {
  if (findSource === s) return;
  findSource = s;
  localStorage.setItem("findSource", s);  // survive reloads: the toggle used to reset
  applySourceUI(s);
  $("#zlib-error").textContent = "";
  $("#zlib-results").innerHTML = "";
  $("#store-pager").hidden = true;
  if (s === "zlib") showQuota();
  if ($("#zlib-search").value.trim()) zlibSearch($("#zlib-search").value);
}
$("#src-zlib").onclick = () => setSource("zlib");
$("#src-annas").onclick = () => setSource("annas");
applySourceUI(findSource = localStorage.getItem("findSource") === "annas" ? "annas" : "zlib");

/* ---------- book store ---------- */
function showStore() {
  $("#zlib-error").textContent = "";
  renderSourceCards();
  refreshQueue();  // fresh shelf/download states before results paint
  if (findSource === "zlib") showQuota();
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
  $("#source-cards").innerHTML =
    (s.zlib
      ? sourceCard("Z-Library", `Connected${s.zlib_domain ? ` · ${s.zlib_domain}` : ""}`,
          `<p class="result-sub" id="store-zlib-quota">Checking daily quota…</p>`)
      : sourceCard("Z-Library", "Not configured",
          `<p class="result-sub">${admin
            ? "Add the shared account under Settings → App settings → Z-Library account."
            : "Ask the admin to add the shared Z-Library account."}</p>`))
    + (s.annas
      ? sourceCard("Anna's Archive", `Member key configured${s.annas_base ? ` · ${s.annas_base}` : ""}`,
          `<p class="result-sub">Free accounts download via slow partner servers automatically.</p>`)
      : sourceCard("Anna's Archive", "Not configured",
          `<p class="result-sub">${admin
            ? "Add a secret key under Settings → App settings → Anna's Archive — no membership needed; downloads fall back to free partner servers."
            : "Ask the admin to configure Anna's Archive."}</p>`));
  $("#src-zlib").hidden = !s.zlib;
  $("#src-annas").hidden = !s.annas;
  $("#store-toolbar").hidden = !s.zlib && !s.annas;
  if (!s[findSource]) setSource(s.zlib ? "zlib" : "annas");  // current source vanished
}

async function showQuota() {
  if (findSource !== "zlib") return;
  const src = findSource;  // the reply may land after the user switched sources
  const el = $("#store-zlib-quota");  // hoisted: the catch below clears it too
  try {
    const l = await api("/api/zlib/limits");
    if (findSource !== src) return;
    if (el) el.textContent = quotaText(l);
  } catch { if (el) el.textContent = ""; /* unconfigured — surfaced on search */ }
}

const quotaText = (l) => (l.total_allowed != null
  ? `Daily quota: ${l.total_remaining ?? "?"} of ${l.total_allowed ?? "?"} downloads left across ${l.accounts.length} account${l.accounts.length === 1 ? "" : "s"}`
  : `Daily quota: ${l.daily_remaining ?? "?"} of ${l.daily_allowed ?? "?"} downloads left`);

let zlibTimer;
let zlibSearchSeq = 0;  // discard stale responses from overlapping searches
let storePage = 1, storePageSize = 20, storeQuery = "";
let queueMap = new Map();  // store id -> queue job (status + in_library), fed by refreshQueue
const QUEUE_CHIP = {
  queued: "Queued", waiting_quota: "Waiting for quota", downloading: "Downloading…",
  processing: "Processing…",
};
function storeStatus(job) {  // chip label for a queue/shelf state, null = none
  if (!job) return null;
  if (job.in_library || job.status === "done") return "On shelf ✓";
  return QUEUE_CHIP[job.status] || null;
}
const STORE_EXTS = ["epub", "pdf", "mobi", "azw", "azw3", "prc", "fb2", "cbz"];
let storeExt = localStorage.getItem("storeExt") || "";
function renderStoreChips() {
  const wrap = $("#store-chips");
  wrap.innerHTML = "";
  for (const [key, label] of [["", "All formats"],
      ...STORE_EXTS.map((e) => [e, e.toUpperCase()])]) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip" + (storeExt === key ? " active" : "");
    chip.textContent = label;
    chip.onclick = () => setStoreExt(key);
    wrap.append(chip);
  }
}
function setStoreExt(ext) {
  if (storeExt === ext) return;
  storeExt = ext;
  localStorage.setItem("storeExt", storeExt);
  renderStoreChips();
  if ($("#zlib-search").value.trim()) zlibSearch($("#zlib-search").value);  // page 1
}
$("#zlib-search").oninput = (e) => {
  clearTimeout(zlibTimer);
  zlibTimer = setTimeout(() => zlibSearch(e.target.value), 400);
};
async function zlibSearch(q, page = 1) {
  const seq = ++zlibSearchSeq;
  $("#zlib-error").textContent = "";
  const box = $("#zlib-results");
  if (!q.trim()) { box.innerHTML = ""; $("#store-pager").hidden = true; return; }
  box.innerHTML = `<div class="skeleton" style="height:84px"></div>`;
  try {
    const { results, total_pages, has_more } = await api(
      `${SOURCES[findSource].search}?q=${encodeURIComponent(q)}&page=${page}`
      + (storeExt ? `&ext=${encodeURIComponent(storeExt)}` : ""));
    if (seq !== zlibSearchSeq) return;  // a newer search superseded this one
    storeQuery = q; storePage = page;
    if (page === 1) storePageSize = results.length || 20;
    box.innerHTML = "";
    if (!results.length) {
      box.innerHTML = `<div class="empty">${page > 1 ? "No more results." : "No results."}</div>`;
    } else {
      const base = (page - 1) * storePageSize;
      results.forEach((r, i) => box.append(resultRow(r, base + i + 1)));
    }
    renderStorePager(results.length, total_pages, has_more, page);
  } catch (err) {
    box.innerHTML = "";
    $("#store-pager").hidden = true;
    $("#zlib-error").textContent = err.message;
  }
}

function renderStorePager(n, totalPages, hasMore, page) {
  const pager = $("#store-pager");
  pager.hidden = !n && page <= 1;  // keep the way back when a later page came up empty
  if (pager.hidden) return;
  $("#store-prev").disabled = page <= 1;
  $("#store-next").disabled = !hasMore;
  $("#store-page").textContent = `page ${page}${totalPages ? ` / ${totalPages}` : ""}`;
}
$("#store-prev").onclick = () => { if (storePage > 1) zlibSearch(storeQuery, storePage - 1); };
$("#store-next").onclick = () => zlibSearch(storeQuery, storePage + 1);
renderStoreChips();

function ratingLine(r) {
  return `★ ${r.rating || "?"}${r.quality ? ` / ${r.quality}` : ""}`;
}

function resultRow(r, rank) {
  const row = document.createElement("div");
  row.className = "result-row";
  row.tabIndex = 0;
  row.setAttribute("role", "button");
  row.dataset.zlibId = String(r.id);
  row.dataset.source = rowSource(r);
  row.innerHTML = `
    <span class="rank" aria-hidden="true">${rank}</span>
    <img loading="lazy" src="${esc(r.cover)}" alt="" onerror="this.removeAttribute('src')">
    <div class="result-main">
      <div class="result-title">${esc(r.name)}</div>
      <div class="result-authors">${esc(r.authors || "—")}</div>
      ${r.publisher ? `<div class="result-sub">${esc(r.publisher)}</div>` : ""}
    </div>
    <div class="result-meta">
      <span class="badge">${r.source === "annas" ? "AA" : "z-lib"}</span>
      ${r.year ? `<span>Year: ${esc(r.year)}</span>` : ""}
      ${r.language ? `<span>Language: ${esc(r.language)}</span>` : ""}
      <span>File: ${esc((r.extension || "?").toUpperCase())}${r.size ? `, ${esc(r.size)}` : ""}</span>
      ${(r.rating || r.quality) ? `<span class="result-rating">${esc(ratingLine(r))}</span>` : ""}
    </div>`;
  const open = () => openDetail(r);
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
    } catch (err) { $("#zlib-error").textContent = err.message; }
  };
  row.querySelector(".result-meta").append(later);
  paintStoreRow(row, r);
  return row;
}

/* shelf/download state on result rows — the queue button doubles as the state
   marker (accent when on shelf), patched in place by the 3s poller */
function paintStoreRow(row, r) {
  const job = rowSource(r) === "annas" ? null : queueMap.get(String(r.id));
  const status = storeStatus(job);
  const later = row.querySelector(".queue-add");
  if (later) {
    later.textContent = status || "Get later";
    later.disabled = !!status;
    later.classList.toggle("on-shelf", !!status && (job?.in_library || job?.status === "done"));
  }
}

function updateStoreRowStates() {
  if (currentView !== "store") return;
  document.querySelectorAll("#zlib-results .result-row[data-zlib-id]").forEach((row) => {
    paintStoreRow(row, { id: row.dataset.zlibId, source: row.dataset.source });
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
  img.hidden = !r.cover;
  if (r.cover) img.src = r.cover;
  img.onerror = () => { img.hidden = true; };
  $("#detail-title").textContent = r.name;
  $("#detail-authors").textContent = r.authors || "—";
  const dl = $("#detail-download");
  dl.disabled = false; dl.textContent = "Get later";
  const link = $("#detail-zlib");
  link.hidden = true;  // third-party data: only http(s) becomes clickable
  if (r.url && /^https?:\/\//i.test(r.url)) { link.href = r.url; link.hidden = false; }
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
    $("#detail-quota").textContent = "";  // anna's archive: no quota endpoint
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
  const seq = ++zlibSearchSeq;  // share the search sequence: last openDetail wins
  $("#related-title").textContent = `More by ${author}`;
  $("#related-strip").innerHTML = `<div class="skeleton" style="height:96px"></div>`;
  section.hidden = false;
  try {
    const { results } = await api(`${SOURCES[rowSource(r)].search}?q=${encodeURIComponent(author)}`);
    if (seq !== zlibSearchSeq || detailBook?.id !== r.id) return;
    const rel = results.filter((b) => b.id !== r.id).slice(0, 6);
    if (!rel.length) { section.hidden = true; return; }
    const strip = $("#related-strip");
    strip.innerHTML = "";
    for (const b of rel) {
      const item = document.createElement("button");
      item.type = "button";
      item.className = "related-item";
      item.title = b.name;
      item.innerHTML = `
        <img loading="lazy" src="${esc(b.cover)}" alt="" onerror="this.remove()">
        <span class="related-name">${esc(b.name)}</span>`;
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
    extension: r.extension, size: r.size } });
  if (j.status === "failed") await api(`/api/zlib/queue/${j.id}/retry`, { method: "POST" });
  queueMap.set(String(j.zlib_id), j);  // instant row feedback; poller refines
  refreshQueue();
  return j;
}

async function refreshQueue() {
  let jobs = [];
  try { ({ jobs } = await api("/api/zlib/queue")); } catch { /* signed out etc. */ }
  queueMap = new Map(jobs.map((j) => [String(j.zlib_id), j]));
  renderQueue(jobs);
  mirrorDetail(jobs);
  updateStoreRowStates();
  refreshQuota();  // downloads burn quota — keep detail/dialog lines live while the poller runs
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
    el.innerHTML = `
      ${j.cover_url
        ? `<img class="queue-cover" loading="lazy" src="${esc(j.cover_url)}" alt="" onerror="this.remove()">`
        : `<div class="queue-cover generated" aria-hidden="true">${initial}</div>`}
      <div class="queue-main">
        <div class="queue-title">${j.source === "annas" ? '<span class="badge">AA</span> ' : ""}${esc(j.title || j.zlib_id)}</div>
        ${j.authors ? `<div class="result-sub">${esc(j.authors)}</div>` : ""}
        <div class="bar ${j.status === "downloading" && !j.bytes_total ? "indeterminate" : ""}${j.status === "processing" ? " indeterminate" : ""}"><div class="bar-fill" style="width:${barWidth(j)}%"></div></div>
        <div class="queue-state ${j.status === "failed" ? "failed" : ""}">${esc(jobStatusLine(j))}</div>
      </div>
      <div class="queue-actions"></div>`;
    const actions = el.querySelector(".queue-actions");
    if (j.status === "failed") {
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
let aiHistory = [];   // {role, content} — client-held; the server keeps nothing
let aiPending = false;
let aiTyping = null;

$("#ai-btn").onclick = () => {
  $("#ai-dialog").showModal();
  $("#ai-starters").hidden = aiHistory.length > 0 || aiPending;
  scrollAi();
  $("#ai-input").focus();
};
$("#ai-close").onclick = () => $("#ai-dialog").close();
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
  $("#ai-error").textContent = "";
  $("#ai-starters").hidden = true;
  const userMsg = document.createElement("div");
  userMsg.className = "ai-msg ai-user";
  userMsg.textContent = text;
  $("#ai-messages").append(userMsg);
  aiHistory.push({ role: "user", content: text });
  aiPending = true;
  setAiPending();
  try {
    const out = await api("/api/ai/chat", { method: "POST", json: { messages: aiHistory.slice(-16) } });
    aiHistory.push({ role: "assistant", content: out.reply });
    const wrap = document.createElement("div");
    wrap.className = "ai-msg ai-ai";
    const body = document.createElement("div");
    body.className = "ai-text";
    body.textContent = out.reply;
    wrap.append(body);
    if (out.actions && out.actions.length) {
      const cards = document.createElement("div");
      cards.className = "ai-actions";
      out.actions.forEach((a) => cards.append(aiActionCard(a)));
      wrap.append(cards);
    }
    $("#ai-messages").append(wrap);
  } catch (e) {
    $("#ai-error").textContent = e.message;
  } finally {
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
    const src = a.source === "annas" ? "annas" : "zlib";
    main.innerHTML = `
      <div class="ai-action-title">${esc(a.name || a.id)}</div>
      <div class="result-sub">${esc([a.authors, (a.extension || "").toUpperCase(), a.size].filter(Boolean).join(" · "))}</div>`;
    apply.textContent = "Add to queue";
    apply.onclick = async () => {
      apply.disabled = true;
      try {
        let j = await api(SOURCES[src].queue, { method: "POST", json: {
          id: a.id, name: a.name, authors: a.authors, cover: a.cover,
          extension: a.extension, size: a.size } });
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
function openReader(id) { location.assign(`/reader.html?id=${id}`); }
function downloadNotes(id) {  // server sets Content-Disposition — plain navigation downloads
  location.assign(`/api/annotations/export.md?book_id=${id}`);
}

/* ---------- home ---------- */
async function loadHome() {
  const books = await api("/api/books");
  const total = books.length;
  const bytes = books.reduce((s, b) => s + (b.size || 0), 0);
  const fromStore = books.filter((b) => b.source === "zlibrary" || b.source === "annas-archive").length;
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

/* ---------- boot ---------- */
async function boot() {
  const qs = new URLSearchParams(location.search);
  const sso = qs.get("sso");
  const ssoError = qs.get("sso_error");
  const ssoOk = qs.get("sso_ok");
  const ssoTab = qs.get("tab");
  if (sso || ssoError || ssoOk || ssoTab) {
    history.replaceState(null, "", location.pathname);
  }
  if (sso === "1") {
    try {
      const res = await api("/api/auth/session", { method: "POST" });
      if (res.token) localStorage.setItem("token", res.token);
    } catch { /* handled by !token() below */ }
  }
  if (!token()) {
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
  $("#auth-view").hidden = true;
  $("#app-view").hidden = false;
  try {
    const me = await api("/api/me");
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
    me_devices = me.devices || [];
    // devices but no send button => admin SMTP missing; say why instead of a dead-end
    $("#smtp-hint").hidden = !(me_devices.length && !me_kindle);
    me_id = me.id;
    me_sources = me.sources || me_sources;
    $("#ai-btn").hidden = !me_sources.ai;
    loadCollections();
    if (sso === "linked" || ssoTab === "sso") {
      show("admin");
      setAdminTab("sso");
      if (ssoError) adminError(ssoError);
    } else {
      show("home");
    }
    refreshQueue();  // badge + resume polling if jobs are active
    window.__booted = true;
  } catch (e) {
    // offline: token present → show the cached shelf anyway; shell + books +
    // covers come from the SW cache. 401 is handled in api() (logout+reload).
    if (e.status !== 401) {
      show("home");
      // show() re-enters loadHome which may throw again — don't let the shelf
      // render die silently and pass for a boot success
      window.__booted = true;
      loadHome().catch((err) => {
        $("#home-stats").innerHTML = `<div class="empty">Couldn’t load your library — ${esc(err.message || "network error")}.</div>`;
      });
    }
  }
}
$("#logout-btn").onclick = logout;
boot();

/* ---------- settings (all users; admin-only sub-tabs gated in boot) ---------- */
let adminTab = "devices";
let zhPage = 1, zhTotal = 1;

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

document.querySelectorAll(".admin-tab").forEach((b) => {
  b.onclick = () => setAdminTab(b.dataset.tab);
});
function setAdminTab(tab) {
  if (me_role !== "admin" && !["devices", "api", "sso"].includes(tab)) tab = "devices";
  adminTab = tab;
  document.querySelectorAll(".admin-tab").forEach((b) =>
    b.classList.toggle("active", b.dataset.tab === tab));
  ["devices", "users", "settings", "zlib", "api", "sso"].forEach((t) => { $(`#admin-${t}`).hidden = t !== tab; });
  $("#admin-error").textContent = "";
  if (tab === "devices") loadDevices();
  if (tab === "users") loadAdminUsers();
  if (tab === "settings") loadAdminSettings();
  if (tab === "zlib") loadAdminZlib();
  if (tab === "api") loadTokens();
  if (tab === "sso") loadUserSso();
}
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
    location.assign(out.url);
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
let docsTab = "api", docsLoaded = false;
async function loadDocs() {
  try {
    const r = await fetch("/docs.html");
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    $("#docs-body").innerHTML = await r.text();
    docsLoaded = true;
    setDocsTab(docsTab);
  } catch (e) {
    $("#docs-error").textContent = `Couldn't load the documentation (${e.message}). Reload to retry.`;
  }
}
function setDocsTab(tab) {
  docsTab = tab;
  document.querySelectorAll("#docs-view .admin-tab").forEach((b) =>
    b.classList.toggle("active", b.dataset.doc === tab));
  document.querySelectorAll("#docs-body > section").forEach((s) => { s.hidden = s.dataset.doc !== tab; });
  $("#docs-error").textContent = "";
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
      try { await api(`/api/kindle/devices/${d.id}`, { method: "DELETE" }); loadDevices(); boot(); }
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
    loadDevices(); boot();  // boot re-gates the shelf's Kindle buttons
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
      <div class="au-email">${esc(u.username)}</div>
      <span class="badge">${esc(u.role)}</span>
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
let me_id = null;  // set in boot(); self-demotion is hidden, backend still guards

$("#admin-user-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    await api("/api/admin/users", { method: "POST", json: {
      username: $("#nu-user").value, password: $("#nu-pass").value, role: $("#nu-role").value } });
    $("#nu-user").value = ""; $("#nu-pass").value = "";
    loadAdminUsers();
  } catch (err) { adminFail(err); }
};

/* ----- settings tab ----- */
const SECRET_FIELDS = {
  "annas.secret_key": "#set-annas-key",
  "ai.api_key": "#set-ai-key",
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
  $("#set-annas-base").value = s["annas.base_url"] || "";
  $("#set-ai-base").value = s["ai.base_url"] || "";
  $("#set-ai-model").value = s["ai.model"] || "";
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
  $("#oidc-test-result").textContent = "";
  updateOidcCallbackUrl();
  for (const [key, sel] of Object.entries(SECRET_FIELDS)) {
    const v = s[key];
    $(sel).placeholder = v?.set ? `saved (…${v.hint.slice(-4)}) — type to replace` : sel.includes("annas") ? "secret key"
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
    "annas.base_url": $("#set-annas-base").value.trim(),
    "ai.base_url": $("#set-ai-base").value.trim(),
    "ai.model": $("#set-ai-model").value.trim(),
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
    registration: $("#set-registration").value,
  };
  for (const [key, sel] of Object.entries(SECRET_FIELDS)) {
    const v = $(sel).value.trim();           // pasted keys often carry trailing ws
    if (v) values[key] = v;                 // typed replacement
    else if (clearFlags.has(key)) values[key] = "";  // explicit clear -> empty value
    // else: leave untouched
  }
  try { await api("/api/admin/settings", { method: "PUT", json: { values } }); loadAdminSettings(); boot(); }  // boot re-gates Kindle buttons (smtp_ready changed)
  catch (err) { adminFail(err); }
};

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
      if (!confirm(`Remove ${a.label || a.email_masked} from the pool?`)) return;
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
