/* Reader: epub/mobi/azw3/fb2/cbz/pdf via foliate-js. PDFs stream page-by-page
   through HTTP Range requests — the whole file is never downloaded up front.
   ?reader=1 prefers the server's linearized PDF derivative when present. */
if ("serviceWorker" in navigator) addEventListener("load", () =>
  navigator.serviceWorker.register("/sw.js").catch(() => {}));
import { lsGet, lsSet } from "/js/utils.js";
import { createClientTransport } from "/js/client_transport.js";
import {
  clearOfflineApiCache,
  createOfflineOutbox,
  generateClientId,
  isTransientError,
  offlineFileUrl,
  tempAnnotationId,
} from "/js/offline_book_cache.js";
import { createNoopFormat, createReaderFormat, parseCbzPageIndex } from "/js/reader_format.js";
import { createReaderProgress } from "/js/reader_progress.js";
import { renderQuoteCard } from "/js/quote_card.js";
const $ = (s) => document.querySelector(s);
let Overlayer = null;  // drawn types for annotations — set when foliate loads (openFoliate)
const urlParams = new URLSearchParams(location.search);
const rawId = urlParams.get("id");
const targetCfi = (urlParams.get("cfi") || "").trim();
if (!rawId || !/^\d+$/.test(rawId)) {
  showOpenError(new Error("invalid book id"));
  throw new Error("invalid book id");
}
const id = encodeURIComponent(rawId);
const headers = {};
let signingOut = false;
async function handleUnauthorized() {
  if (signingOut) return;
  signingOut = true;
  await clearOfflineApiCache();
  location.assign("/");
}
const transport = createClientTransport({ onUnauthorized: handleUnauthorized });
const outbox = createOfflineOutbox();
let syncStatusTimer = null;
function setSyncStatus(msg = "", { autoClearMs = 0 } = {}) {
  clearTimeout(syncStatusTimer);
  syncStatusTimer = null;
  const el = $("#offline-sync-status");
  if (!el) return;
  el.textContent = msg;
  el.hidden = !msg;
  if (msg && autoClearMs > 0) {
    syncStatusTimer = setTimeout(() => {
      if (el.textContent === msg) { el.textContent = ""; el.hidden = true; }
    }, autoClearMs);
  }
}
async function drainOutboxAndRefresh() {
  const res = await outbox.drain({ transport }).catch(() => ({ synced: 0, remaining: 0, stopped: true }));
  if (res.synced > 0) {
    setSyncStatus(res.remaining > 0 ? "Saved offline — will sync" : "Synced", { autoClearMs: res.remaining > 0 ? 0 : 2500 });
    if (view && (readerFormat.supportsAnnotations || readerFormat.supportsBookmarks)) {
      await loadAnnotations();
      if (!$("#anno-panel")?.hidden) renderAnnoList();
      syncBookmarkBtn();
    }
  } else if (res.remaining > 0) {
    setSyncStatus("Saved offline — will sync");
  }
}
addEventListener("online", () => { drainOutboxAndRefresh(); });

const progress = createReaderProgress({
  bookId: id,
  transport,
  storage: { get: lsGet, set: lsSet },
  outbox,
  heartbeatMs: 60_000,
  idleTimeoutMs: 120_000,
  onStatus: (msg) => setSyncStatus(msg),
});

let book;
try {
  book = await transport.request(`/api/books/${id}`);
} catch (err) {
  if (err?.status !== 401) showOpenError(err);
  throw err;
}
$("#title").textContent = book.title || "";
$("#load-title").textContent = book.title || "Opening…";

/* ---- reader settings (global, like the old reader-font) ----
   Invariant (test_frontend.py enforces it): settings keys ARE localStorage
   suffixes — put(k) writes "reader-<k>", reads come back via get(). */
const get = (k, d) => lsGet(k) ?? d;
const THEMES = ["day", "sepia", "night"];
const validTheme = (t) => (THEMES.includes(t) ? t : "day");
const rawTheme = get("reader-theme", "day");
const settings = {
  theme: validTheme(rawTheme),
  "font-family": get("reader-font-family", "literata"),
  lineheight: get("reader-lineheight", "1.6"),
  align: get("reader-align", "justify"),
  margin: get("reader-margin", "32px"),
  flow: get("reader-flow", "paginated"),
};
const put = (k, v) => { settings[k] = v; lsSet(`reader-${k}`, v); };
if (rawTheme !== settings.theme) put("theme", settings.theme);
const rawSavedFont = lsGet("reader-font-family");
const profileKey = (book.ext === "pdf" || book.ext === "cbz") ? book.ext : "epub";
let savedProfileFont = "";
try {
  const rawProf = lsGet(`reader-profile-${profileKey}`);
  if (rawProf) {
    const p = JSON.parse(rawProf);
    if (p && typeof p === "object") {
      if (p.theme) put("theme", validTheme(String(p.theme)));
      if (p.fontFamily) {
        savedProfileFont = String(p.fontFamily);
        put("font-family", savedProfileFont);
      }
      if (p.lineheight) put("lineheight", String(p.lineheight));
      if (p.align) put("align", String(p.align));
      if (p.margin) put("margin", String(p.margin));
      if (p.flow) put("flow", String(p.flow));
      if (typeof p.fontPx === "number" && p.fontPx >= 11 && p.fontPx <= 28) lsSet("reader-font", String(p.fontPx));
      if (typeof p.fixedZoom === "string") lsSet("reader-fixed-zoom", p.fixedZoom);
      if (typeof p.cbzRtl === "boolean") lsSet("reader-cbz-rtl", p.cbzRtl ? "1" : "0");
    }
  }
} catch {}
document.body.dataset.theme = settings.theme;
if (book.ext === "pdf") document.body.classList.add("reading-pdf");  // enables canvas filters

/* theme colours live in app.css tokens — read them so injected book CSS stays in sync */
const themeColors = () => {
  const css = getComputedStyle(document.body);
  return ["paper", "ink", "ink-soft", "accent"].map(v => css.getPropertyValue(`--${v}`).trim());
};
/* ---- platform detection: iOS browsers lie differently (iOS 26 WebKit reports
   env(safe-area-inset-*) as 0 with the floating chrome overlaying the page) —
   adapt insets + viewport height per platform ---- */
const ua = navigator.userAgent;
const iOS = /iP(hone|ad|od)/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1); // incl. iPadOS
const browser = /CriOS/.test(ua) ? "chrome-ios" : /FxiOS/.test(ua) ? "firefox-ios"
  : /EdgiOS/.test(ua) ? "edge-ios" : iOS ? "safari-ios" : /Android/.test(ua) ? "chrome-android" : "desktop";
const standalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
document.body.dataset.os = iOS ? "ios" : /Android/.test(ua) ? "android" : "desktop";
document.body.dataset.browser = browser;
if (standalone) document.body.dataset.standalone = "";

/* ---- safe-area resolution: probe env() and fall back when it reads 0 ---- */
function probeSafeInset(side) {  // "top" | "bottom" — computed px value of env()
  const probe = document.createElement("div");
  probe.style.cssText = `position:absolute;visibility:hidden;padding-${side}:env(safe-area-inset-${side},0px)`;
  document.body.appendChild(probe);
  const cs = getComputedStyle(probe);
  const v = parseFloat(side === "bottom" ? cs.paddingBottom : cs.paddingTop) || 0;
  probe.remove();
  return v;
}
function resolveSafeInsets() {
  const root = document.documentElement.style;
  root.setProperty("--safe-top", `max(env(safe-area-inset-top, 0px), ${probeSafeInset("top")}px)`);
  root.setProperty("--safe-bottom", `max(env(safe-area-inset-bottom, 0px), ${probeSafeInset("bottom")}px)`);
  if (iOS && !standalone && probeSafeInset("top") === 0) {
    // device-keyed fallbacks, portrait CSS px — iOS 26 keeps env() at 0 (user device:
    // iPhone Safari 26, screenshot-verified)
    const h = Math.round(screen.height);  // portrait CSS px
    const top = h <= 736 ? 20 : h >= 852 ? 59 : 48;  // SE/8 : Dynamic Island : notch era
    root.setProperty("--safe-top", `max(env(safe-area-inset-top, 0px), ${top}px)`);
    root.setProperty("--safe-bottom", `max(env(safe-area-inset-bottom, 0px), 21px)`);
  }
}
resolveSafeInsets();
addEventListener("orientationchange", resolveSafeInsets);

/* ---- real visible height (iOS 26 floating chrome overlays the page and
   innerHeight/100dvh report the full screen) ---- */
let appHFocusGuard = () => document.activeElement?.closest("input, select, textarea");
let appHTimer = null;
function applyAppHeight() {
  if (appHFocusGuard()) return;  // keyboard is open — vv shrinks for it, don't shrink the reader
  let h = Math.round(visualViewport?.height || innerHeight);
  // iOS 26 floating chrome sometimes reports the FULL screen height (screenshot-verified:
  // bottom bar landed behind the address pill) — clamp only that generation: iOS <= 25
  // reports real collapsed-chrome vv (clamping would over-shrink ~60px), iPad desktop-mode
  // UA reports OS 10_x, and undefined must skip (NaN === 26 is false).
  const iOSVer = parseInt((ua.match(/OS (\d+)_/) || [])[1], 10);
  if (iOS && !standalone && iOSVer === 26) h = Math.min(h, Math.round(screen.height) - 110);
  if (h > 0) document.documentElement.style.setProperty("--app-h", `${h}px`);
}
visualViewport?.addEventListener("resize", () => {
  clearTimeout(appHTimer);
  appHTimer = setTimeout(applyAppHeight, 150);  // toolbar collapse fires several resizes
});
applyAppHeight();

/* ---- theme-tinted browser chrome: iOS 26 floating chrome picks up theme-color ---- */
function syncThemeColor() {
  const meta = document.querySelector('#meta-theme');
  if (meta) meta.content = getComputedStyle(document.body).getPropertyValue("--paper").trim();
}
syncThemeColor();

/* on-device diagnosis: /reader.html?id=N&debug=platform (LAN origin bypasses CF) */
if (new URLSearchParams(location.search).get("debug") === "platform") {
  const chip = document.createElement("div");
  const vv = Math.round(visualViewport?.height || 0);
  const envTop = getComputedStyle(document.documentElement).getPropertyValue("--safe-top");
  chip.style.cssText = "position:fixed;right:8px;top:8px;z-index:99;padding:4px 8px;" +
    "font:11px/1.4 monospace;background:rgba(0,0,0,.75);color:#fff;border-radius:6px;pointer-events:none";
  chip.textContent = `${document.body.dataset.os} · ${browser} · ${standalone ? "standalone" : "browser"} · vv=${vv} ih=${innerHeight} safe-top=${envTop}`;
  document.body.appendChild(chip);
}

const FONTS = {
  literata: "'Literata', Georgia, serif",
  georgia: "Georgia, 'Times New Roman', serif",
  sans: "system-ui, -apple-system, 'Segoe UI', sans-serif",
};
// book sections load as blob: documents — font URLs inside them must be absolute
// and match the content-stamped ?v=... URLs emitted in reader.html / sw.js SHELL.
function literataFontRules() {
  const rules = [];
  for (const st of document.head?.querySelectorAll?.("style") || []) {
    const matches = (st.textContent || "").match(/@font-face\s*\{[^}]*font-family:\s*['"]Literata['"][^}]*\}/gi);
    if (!matches) continue;
    for (const block of matches) {
      rules.push(block.replace(/url\(\s*(['"]?)([^'")]+)\1\s*\)/gi, (_, _q, u) =>
        `url('${new URL(u, location.href)}')`));
    }
  }
  if (rules.length) return rules.join("\n  ");
  return `@font-face { font-family: 'Literata';
    src: url('${new URL('/fonts/Literata-VF.woff2', location.href)}') format('woff2');
    font-weight: 200 900; font-style: normal; font-display: swap; }
  @font-face { font-family: 'Literata';
    src: url('${new URL('/fonts/Literata-Italic-VF.woff2', location.href)}') format('woff2');
    font-weight: 200 900; font-style: italic; font-display: swap; }
  @font-face { font-family: 'Literata';
    src: url('${new URL('/fonts/Literata-VF-viet.woff2', location.href)}') format('woff2');
    font-weight: 200 900; font-style: normal; font-display: swap;
    unicode-range: U+0102-0103, U+0110-0111, U+0128-0129, U+0168-0169, U+01A0-01A1, U+01AF-01B0, U+0300-0301, U+0303-0304, U+0308-0309, U+0323, U+0329, U+1EA0-1EF9, U+20AB; }
  @font-face { font-family: 'Literata';
    src: url('${new URL('/fonts/Literata-Italic-VF-viet.woff2', location.href)}') format('woff2');
    font-weight: 200 900; font-style: italic; font-display: swap;
    unicode-range: U+0102-0103, U+0110-0111, U+0128-0129, U+0168-0169, U+01A0-01A1, U+01AF-01B0, U+0300-0301, U+0303-0304, U+0308-0309, U+0323, U+0329, U+1EA0-1EF9, U+20AB; }`;
}
const FONT_URLS = {
  literata: literataFontRules(),
};
const savedFontFamily = rawSavedFont;
/* stale/removed font keys (e.g. pre-2026-09 'serif') heal to the default —
   otherwise the select renders blank and applyStyles() injects no @font-face */
if (!FONTS[settings["font-family"]]) put("font-family", "literata");

let view = null;
let fontPx = parseFloat(lsGet("reader-font")) || 18;  // size — separate key from font-family

function saveFormatProfile(silent = false) {
  lsSet(`reader-profile-${profileKey}`, JSON.stringify({
    theme: settings.theme,
    fontFamily: settings["font-family"],
    fontPx,
    lineheight: settings.lineheight,
    align: settings.align,
    margin: settings.margin,
    flow: settings.flow,
    fixedZoom: lsGet("reader-fixed-zoom") || "",
    cbzRtl: lsGet("reader-cbz-rtl") === "1",
  }));
  const el = $("#profile-status");
  if (el) el.textContent = silent ? `${profileKey.toUpperCase()} profile` : `${profileKey.toUpperCase()} profile saved`;
}
if ($("#profile-status")) $("#profile-status").textContent = `${profileKey.toUpperCase()} profile`;

async function loadCustomFonts() {
  try {
    const fonts = await transport.request("/api/fonts");
    if (!Array.isArray(fonts) || !fonts.length) return;
    const sel = $("#font-family");
    for (const f of fonts) {
      const key = `custom:${f.filename}`;
      const fmt = f.ext === "ttf" ? "truetype" : f.ext === "otf" ? "opentype" : "woff2";
      const absUrl = new URL(f.url, location.href).href;
      const safeFamily = String(f.family || f.filename).replace(/\\/g, "\\\\").replace(/'/g, "\\'");
      const rule = `@font-face { font-family: '${safeFamily}'; src: url('${absUrl}') format('${fmt}'); font-display: swap; }`;
      FONTS[key] = `'${safeFamily}', Georgia, serif`;
      FONT_URLS[key] = rule;
      const st = document.createElement("style");
      st.textContent = rule;
      document.head.append(st);
      if (sel && ![...sel.options].some((o) => o.value === key)) {
        const opt = document.createElement("option");
        opt.value = key;
        opt.textContent = f.family || f.filename;
        sel.append(opt);
      }
    }
    const preferred = savedProfileFont || savedFontFamily;
    if (preferred && FONTS[preferred]) {
      put("font-family", preferred);
      if (sel) sel.value = preferred;
      saveFormatProfile(true);
      applyStyles();
    }
  } catch {}
}
loadCustomFonts();

function applyStyles() {
  if (!view || view.isFixedLayout) return;  // PDF/CBZ render canvases — no book CSS to restyle
  const [bg, fg, , accent] = themeColors();
  const justify = settings.align === "justify";
  view.renderer.setStyles(`
    ${FONT_URLS[settings["font-family"]] || ""}
    html { background: ${bg} !important; }
    body { font-family: ${FONTS[settings["font-family"]] || FONTS.literata} !important;
           background: ${bg} !important; color: ${fg} !important;
           font-size: ${fontPx}px !important;
           line-height: ${settings.lineheight} !important;
           ${justify ? `text-align: justify !important; -webkit-hyphens: auto !important; hyphens: auto !important;
             -webkit-hyphenate-limit-before: 3 !important; -webkit-hyphenate-limit-after: 3 !important;
             hyphenate-limit-chars: 6 3 3 !important; text-wrap: pretty !important;` : "text-align: left !important;"} }
    p { widows: 2 !important; orphans: 2 !important;
        /* Calibre books ship p{margin:1em 0} — margins stack at page breaks as
           dead space at the top of every page. Normalize: justified = indent
           convention (no gaps); left = modest spacing (no indent to collapse on). */
        margin: ${justify ? "0" : "0.6em 0"} !important; }
    h1, h2, h3, h4, h5, h6 { margin: 0.7em 0 0.5em !important; }
    p + p { ${justify ? "text-indent: 1.5em !important;" : ""} }
    a { color: ${accent} !important; }
    html { -webkit-text-size-adjust: 100%; }
    ::selection { background: ${accent}; color: ${bg}; }
  `);
}

function applyLayout() {
  if (!view) return;
  view.renderer.setAttribute("flow", settings.flow);
  // paginator consumes margin as a CSS length (minmax(var(--_margin), 1fr));
  // a unitless value invalidates the grid rows and the page renders at ~45%
  // height — normalize any legacy unitless reader-margin (no migration needed)
  const marginPx = /^\d+(\.\d+)?$/.test(settings.margin) ? settings.margin + "px" : settings.margin;
  view.renderer.setAttribute("margin", marginPx);
  if (!matchMedia("(prefers-reduced-motion: reduce)").matches)
    view.renderer.setAttribute("animated", "");  // 300ms eased page turns
  if (view.isFixedLayout) applyZoom();
}

function applyZoom() {  // fit-page is tiny on phones — fit width in narrow viewports
  if (!view?.renderer) return;  // resize before the book opened
  const chosen = ($("#fixed-zoom")?.value || lsGet("reader-fixed-zoom") || "").trim();
  if (chosen) {
    view.renderer.setAttribute("zoom", chosen);
    return;
  }
  const auto = innerWidth < 700 || innerHeight < 500 ? "fit-width" : "fit-page";
  view.renderer.setAttribute("zoom", auto);
}
addEventListener("resize", applyZoom);

function applySettings() {
  document.body.dataset.theme = settings.theme;
  applyStyles();
  applyLayout();
}

/* ---- chrome visibility (Yomu-style auto-hiding bars) ---- */
function toggleChrome() {
  document.body.classList.toggle("chrome-hidden");
}
// keep controls usable from the keyboard: bars stay visible while focus is inside them
document.addEventListener("focusin", (e) => {
  if (e.target.closest("#top-bar, #bottom-bar")) document.body.classList.remove("chrome-hidden");
});

/* ---- annotations: highlights, notes, bookmarks ---- */
const annos = new Map();  // id -> {id, cfi, text, note, color, kind, shared, is_own, username}
const annosByKey = new Map();  // "anno:<id>" -> anno (unique overlay key across Book Club members)
const annosByValue = new Map();  // cfi -> anno (fallback preferring is_own)
let includeSharedAnnos = lsGet("reader-anno-shared") === "1";
if ($("#anno-include-shared")) $("#anno-include-shared").checked = includeSharedAnnos;
let selTimer = null, selRange = null, selCfi = "", selText = "", selIndex = -1;
let readerFormat = createNoopFormat({ isPdf: book.ext === "pdf" });

function annoOverlayKey(a) {
  return a?.id != null ? `anno:${a.id}` : a?.cfi;
}

function indexAnnotation(a) {
  annos.set(a.id, a);
  const k = annoOverlayKey(a);
  if (k) annosByKey.set(k, a);
  if (!annosByValue.has(a.cfi) || a.is_own !== false) annosByValue.set(a.cfi, a);
}

function unindexAnnotation(a) {
  annos.delete(a.id);
  const k = annoOverlayKey(a);
  if (k) annosByKey.delete(k);
  if (annosByValue.get(a.cfi)?.id === a.id) {
    annosByValue.delete(a.cfi);
    for (const other of annos.values()) {
      if (other.cfi === a.cfi && (!annosByValue.has(a.cfi) || other.is_own !== false)) {
        annosByValue.set(a.cfi, other);
      }
    }
  }
}

function lookupAnnotation(keyOrValue) {
  if (!keyOrValue) return null;
  return annosByKey.get(keyOrValue) ?? annosByValue.get(keyOrValue) ?? null;
}

async function loadAnnotations() {
  if (!readerFormat.supportsAnnotations && !readerFormat.supportsBookmarks) return;
  const prev = [...annos.values()];
  annos.clear();
  annosByKey.clear();
  annosByValue.clear();
  readerFormat.clearAllAnnotations(prev);
  let items = [];
  const qs = includeSharedAnnos ? "?include_shared=1" : "";
  try { items = await transport.request(`/api/books/${id}/annotations${qs}`); } catch { items = []; }
  items = await outbox.applyPendingAnnotations(id, items);
  for (const a of items) {
    if (a.is_own === undefined) a.is_own = true;
    indexAnnotation(a);
  }
  // Draw shared annotations first so own highlights sit on top for hit-testing on identical CFIs
  const ordered = [...annos.values()].sort((a, b) => Number(a.is_own !== false) - Number(b.is_own !== false));
  await readerFormat.syncAllAnnotations(ordered);
}

/* selection popover — coordinate mapping across blob iframes is flaky, so this
   is the plan's fallback: a fixed action pill above the bottom bar (ponytail: position-independent beats iframe rect math) */
function hideSelPop() { $("#sel-pop").hidden = true; }

function extractContextSentence(sel, selectedText) {
  try {
    const raw = (sel.anchorNode?.textContent || sel.focusNode?.textContent || "").replace(/\s+/g, " ").trim();
    const needle = String(selectedText || "").replace(/\s+/g, " ").trim();
    if (!raw) return needle.slice(0, 300);
    if (raw.length <= 300) return raw;
    const idx = needle ? raw.toLowerCase().indexOf(needle.toLowerCase()) : -1;
    if (idx < 0) return raw.slice(0, 300);
    // Expand to nearest sentence boundaries within ~300 chars
    let start = idx;
    while (start > 0 && idx - start < 140 && !".!?".includes(raw[start - 1])) start--;
    let end = idx + needle.length;
    while (end < raw.length && end - (idx + needle.length) < 140 && !".!?".includes(raw[end])) end++;
    if (end < raw.length && ".!?".includes(raw[end])) end++;
    return raw.slice(start, end).trim().slice(0, 320);
  } catch {
    return String(selectedText || "").trim().slice(0, 300);
  }
}

let selContext = "";

function onSelectionChange() {
  if (!readerFormat.supportsAnnotations) return;
  clearTimeout(selTimer);
  selTimer = setTimeout(() => {
    const sel = getActiveSelection();
    if (!sel || sel.isCollapsed) { hideSelPop(); return; }
    const contents = view.renderer.getContents();
    const entry = contents.find(c => c.doc === sel.anchorNode?.getRootNode?.());
    if (!entry) { hideSelPop(); return; }
    try {
      const range = sel.getRangeAt(0);
      const captured = readerFormat.captureSelection(entry, range);
      if (!captured?.cfi) { hideSelPop(); return; }
      selCfi = captured.cfi;
      selText = String(sel).slice(0, 2000);
      selContext = extractContextSentence(sel, selText);
      selRange = range;
      selIndex = entry.index;
    } catch { hideSelPop(); return; }
    $("#sel-pop").hidden = false;
  }, 300);
}

function getActiveSelection() {  // selection lives inside blob-iframe docs, not the top document
  for (const { doc } of view.renderer.getContents()) {
    const sel = doc.getSelection?.();
    if (sel && !sel.isCollapsed && sel.rangeCount) return sel;
  }
  return null;
}

function onDocSelection() {  // fires on the SECTION doc — iframe selections don't reach the top document
  if (!readerFormat.supportsAnnotations) return;
  clearTimeout(selTimer);
  selTimer = setTimeout(onSelectionChange, 300);
}
document.addEventListener("selectionchange", onDocSelection);

let noteTarget = null;  // null = creating new selection note; annotation obj = editing existing
let noteColor = "yellow";
let noteKind = "highlight";

function syncNoteKindUI() {
  document.querySelectorAll("[data-note-color]").forEach((b) =>
    b.classList.toggle("active", noteKind !== "underline" && b.dataset.noteColor === noteColor));
  $("#note-under").classList.toggle("active", noteKind === "underline" || noteColor === "under");
}

function setNoteError(msg = "") {
  let el = $("#note-error");
  if (!el && msg) {
    el = document.createElement("div");
    el.id = "note-error";
    el.setAttribute("role", "alert");
    el.style.cssText = "color:var(--danger);font-size:12px;margin-top:4px;";
    $("#note-pop .pop-row:last-child")?.before(el);
  }
  if (el) { el.textContent = msg; el.hidden = !msg; }
}

function openNotePop(opts) {
  hideSelPop();
  $("#dict-pop").hidden = true;
  $("#ai-passage-pop").hidden = true;
  $("#translate-pop").hidden = true;
  $("#quote-pop").hidden = true;
  setNoteError("");
  noteTarget = opts.anno || null;
  const isOther = !!(noteTarget && noteTarget.is_own === false);
  noteColor = opts.color || "yellow";
  noteKind = opts.kind || "highlight";
  syncNoteKindUI();
  $("#note-text").value = opts.note || "";
  $("#note-text").readOnly = isOther;
  if ($("#note-tags")) {
    $("#note-tags").value = noteTarget?.tags || opts.tags || "";
    $("#note-tags").disabled = isOther;
  }
  if ($("#note-shared")) $("#note-shared").checked = !!noteTarget?.shared;
  if ($("#note-shared-wrap")) $("#note-shared-wrap").hidden = isOther;
  $("#note-save").hidden = isOther;
  $("#note-del").hidden = !noteTarget || isOther;
  $("#note-pop").hidden = false;
  if (!isOther) $("#note-text").focus();
}
function hideNotePop() { setNoteError(""); $("#note-pop").hidden = true; noteTarget = null; }

async function saveHighlightWithColor(color, kind = "highlight") {
  if (!selCfi) return;
  const clientId = generateClientId();
  const clientTs = new Date().toISOString();
  const payload = { cfi: selCfi, text: selText, note: "", kind, color, shared: false, tags: "" };
  let a = null;
  try {
    a = await transport.request(`/api/books/${id}/annotations`, {
      method: "POST", json: { ...payload, client_id: clientId, client_ts: clientTs },
    });
  } catch (err) {
    if (err?.status === 401) return;
    if (!isTransientError(err)) {
      setSyncStatus(`Could not save highlight: ${err?.message || "error"}`, { autoClearMs: 4000 });
      return;
    }
    await outbox.enqueue({ op: "annotation_create", bookId: Number(rawId), clientId, clientTs, payload });
    a = {
      id: tempAnnotationId(clientId),
      _clientId: clientId,
      _offlinePending: true,
      book_id: Number(rawId),
      ...payload,
      shared: 0,
      created_at: clientTs,
    };
    setSyncStatus("Saved offline — will sync");
  }
  if (!a) return;
  a.is_own = true;
  indexAnnotation(a);
  readerFormat.drawAnnotation(a);
  hideSelPop(); getActiveSelection()?.removeAllRanges?.();
}

document.querySelectorAll("[data-hl-color]").forEach((btn) => {
  btn.onclick = () => saveHighlightWithColor(btn.dataset.hlColor, "highlight");
});
$("#sel-highlight").onclick = () => saveHighlightWithColor("under", "underline");
$("#sel-note").onclick = () => {
  if (!selCfi) return;
  openNotePop({ anno: null, color: "yellow", kind: "highlight", note: "" });
};
let lastDefine = null;
let defineGen = 0;
let defineAbort = null;
async function saveVocabEntry(payload, btn) {
  if (!btn) return;
  btn.disabled = true;
  btn.textContent = "Saving…";
  try {
    const out = await transport.request("/api/vocab", {
      method: "POST",
      json: payload,
    });
    btn.textContent = out.merged ? "Updated ✓" : "Saved ✓";
  } catch (err) {
    if (err?.status === 401) return;
    btn.textContent = "+ Save to Vocab";
    btn.disabled = false;
    setNoteError("");
    const bodyEl = btn.closest("#dict-pop, #translate-pop")?.querySelector(".pop-body");
    if (bodyEl) bodyEl.textContent += `\n\nSave failed: ${err?.message || "error"}`;
  }
}

function cleanLookupWord(text) {
  const first = String(text || "").trim().split(/\s+/)[0] || "";
  return first.replace(/^[^\p{L}\p{M}-]+|[^\p{L}\p{M}-]+$/gu, "").slice(0, 64);
}

function defaultVocabPhrase(text) {
  const trimmed = String(text || "").trim().replace(/\s+/g, " ");
  if (trimmed.length <= 60) return trimmed;
  const cut = trimmed.slice(0, 60);
  const lastSpace = cut.lastIndexOf(" ");
  return (lastSpace >= 20 ? cut.slice(0, lastSpace) : cut).trim();
}

$("#sel-define").onclick = async () => {
  const word = cleanLookupWord(selText);
  if (!word) return;
  const gen = ++defineGen;
  defineAbort?.abort();
  const ac = defineAbort = new AbortController();
  hideSelPop(); hideNotePop(); $("#ai-passage-pop").hidden = true; $("#translate-pop").hidden = true; $("#quote-pop").hidden = true;
  $("#dict-word").textContent = word;
  $("#dict-body").textContent = "Looking up…";
  const saveBtn = $("#dict-save-vocab");
  if (saveBtn) { saveBtn.hidden = false; saveBtn.disabled = false; saveBtn.textContent = "+ Save to Vocab"; }
  lastDefine = { word, definition: "", context_sentence: selContext || selText, cfi: selCfi || "" };
  $("#dict-pop").hidden = false;
  try {
    const data = await transport.request(`/api/define?word=${encodeURIComponent(word)}`, {
      signal: ac.signal,
    });
    if (gen !== defineGen) return;
    const lines = (data.meanings || []).map((m) => `${m.part ? m.part + ": " : ""}${m.definition}`);
    const defText = lines.length ? lines.join("\n\n") : "No definition found. You can still save this word to Vocab.";
    $("#dict-body").textContent = defText;
    if (lines.length && lastDefine) lastDefine.definition = lines.join("\n\n");
    if (saveBtn) saveBtn.hidden = false;
  } catch (e) {
    if (e?.name === "AbortError" || e?.status === 401 || gen !== defineGen) return;
    $("#dict-body").textContent = typeof e?.status === "number"
      ? "No definition found. You can still save this word to Vocab."
      : "Dictionary lookup unavailable (offline?). You can still save this word to Vocab.";
    if (saveBtn) saveBtn.hidden = false;
  }
};
$("#dict-save-vocab")?.addEventListener("click", () => {
  if (!lastDefine || !lastDefine.word) return;
  saveVocabEntry({
    word: lastDefine.word,
    definition: lastDefine.definition || "",
    context_sentence: lastDefine.context_sentence,
    book_id: Number(rawId),
    cfi: lastDefine.cfi,
  }, $("#dict-save-vocab"));
});
$("#dict-close").onclick = () => { defineGen++; defineAbort?.abort(); $("#dict-pop").hidden = true; };

if (book.ai_enabled) {
  $("#sel-ai").hidden = false;
  $("#sel-translate").hidden = false;
}
$("#sel-ai").onclick = async () => {
  const excerpt = (selText || "").trim().slice(0, 1200);
  if (!excerpt) return;
  hideSelPop(); hideNotePop(); $("#dict-pop").hidden = true; $("#translate-pop").hidden = true; $("#quote-pop").hidden = true;
  $("#ai-passage-body").textContent = "Thinking…";
  $("#ai-passage-pop").hidden = false;
  try {
    const out = await transport.request("/api/ai/chat", {
      method: "POST",
      json: {
        messages: [{
          role: "user",
          content: `In "${book.title || "this book"}"${book.authors ? ` by ${book.authors}` : ""}, briefly explain or give context for this passage:\n\n"${excerpt}"`,
        }],
      },
    });
    $("#ai-passage-body").textContent = out.reply || "(empty reply)";
  } catch (e) {
    if (e?.status === 401) return;
    $("#ai-passage-body").textContent = `AI error: ${e.message}`;
  }
};
$("#ai-passage-close").onclick = () => { $("#ai-passage-pop").hidden = true; };

/* ---- inline AI translation ---- */
let lastTranslateText = "";
let lastTranslateResult = "";
let lastTranslateContext = "";
let lastTranslateCfi = "";
let translateAbort = null;
$("#translate-lang").value = lsGet("reader-translate-lang") || "Vietnamese";
async function runTranslate(text) {
  if (!text) return;
  translateAbort?.abort();
  const ac = translateAbort = new AbortController();
  const saveBtn = $("#translate-save-vocab");
  if (saveBtn) { saveBtn.hidden = false; saveBtn.disabled = false; saveBtn.textContent = "+ Save to Vocab"; }
  lastTranslateResult = "";
  $("#translate-body").textContent = "Translating…";
  try {
    const out = await transport.request("/api/translate", {
      method: "POST",
      signal: ac.signal,
      json: {
        text: text.slice(0, 3000),
        target_lang: $("#translate-lang").value,
        context: [book.title, book.authors].filter(Boolean).join(" — ").slice(0, 500),
      },
    });
    if (translateAbort === ac) {
      lastTranslateResult = out.translation || "";
      $("#translate-body").textContent = lastTranslateResult || "(empty translation)";
      if (saveBtn) saveBtn.hidden = false;
    }
  } catch (e) {
    if (e?.name === "AbortError" || e?.status === 401) return;
    if (translateAbort === ac) {
      $("#translate-body").textContent = `Translation error: ${e.message}`;
      if (saveBtn) saveBtn.hidden = false;
    }
  }
}
$("#sel-translate").onclick = () => {
  const excerpt = (selText || "").trim().slice(0, 3000);
  if (!excerpt) return;
  lastTranslateText = excerpt;
  lastTranslateContext = selContext || excerpt;
  lastTranslateCfi = selCfi || "";
  const wordInput = $("#translate-vocab-word");
  if (wordInput) wordInput.value = defaultVocabPhrase(excerpt);
  hideSelPop(); hideNotePop(); $("#dict-pop").hidden = true; $("#ai-passage-pop").hidden = true; $("#quote-pop").hidden = true;
  $("#translate-pop").hidden = false;
  runTranslate(lastTranslateText);
};
$("#translate-save-vocab")?.addEventListener("click", () => {
  const wordInput = $("#translate-vocab-word");
  const word = (wordInput ? wordInput.value : defaultVocabPhrase(lastTranslateText)).trim().slice(0, 200);
  if (!word) { wordInput?.focus(); return; }
  saveVocabEntry({
    word,
    translation: lastTranslateResult || "",
    target_lang: $("#translate-lang").value,
    context_sentence: lastTranslateContext,
    book_id: Number(rawId),
    cfi: lastTranslateCfi,
  }, $("#translate-save-vocab"));
});
$("#translate-lang").onchange = (e) => {
  lsSet("reader-translate-lang", e.target.value);
  if (!$("#translate-pop").hidden && lastTranslateText) runTranslate(lastTranslateText);
};
$("#translate-retry").onclick = () => { if (lastTranslateText) runTranslate(lastTranslateText); };
$("#translate-close").onclick = () => { translateAbort?.abort(); $("#translate-pop").hidden = true; };

/* ---- shareable quote card ---- */
let lastQuoteCanvas = null;
let lastQuoteText = "";
$("#sel-quote").onclick = () => {
  const excerpt = (selText || "").trim().slice(0, 800);
  if (!excerpt) return;
  hideSelPop(); hideNotePop(); $("#dict-pop").hidden = true; $("#ai-passage-pop").hidden = true; $("#translate-pop").hidden = true;
  lastQuoteText = excerpt;
  lastQuoteCanvas = renderQuoteCard(excerpt, book.title || "", book.authors || "");
  $("#quote-preview").src = lastQuoteCanvas.toDataURL("image/png");
  $("#quote-pop").hidden = false;
};
$("#quote-close").onclick = () => { $("#quote-pop").hidden = true; };
$("#quote-download").onclick = () => {
  if (!lastQuoteCanvas) return;
  const a = document.createElement("a");
  a.href = lastQuoteCanvas.toDataURL("image/png");
  a.download = `quote-book-${id}.png`;
  a.click();
};
$("#quote-copy").onclick = async () => {
  if (!lastQuoteCanvas) return;
  const btn = $("#quote-copy");
  try {
    const blob = await new Promise((res) => lastQuoteCanvas.toBlob(res, "image/png"));
    if (blob && typeof ClipboardItem !== "undefined" && navigator.clipboard?.write) {
      await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
    } else {
      await navigator.clipboard.writeText(`“${lastQuoteText}” — ${book.authors ? book.authors + ", " : ""}${book.title || ""}`);
    }
    btn.textContent = "Copied ✓";
  } catch {
    btn.textContent = "Copy failed";
  }
  setTimeout(() => { btn.textContent = "Copy"; }, 1500);
};

document.querySelectorAll("[data-note-color]").forEach((btn) => {
  btn.onclick = () => { noteColor = btn.dataset.noteColor; noteKind = "highlight"; syncNoteKindUI(); };
});
$("#note-under").onclick = () => { noteColor = "under"; noteKind = "underline"; syncNoteKindUI(); };
$("#note-cancel").onclick = hideNotePop;
async function deleteAnnotationOfflineAware(a) {
  const clientTs = new Date().toISOString();
  const isTemp = a._offlinePending && a._clientId && a.id < 0;
  if (isTemp) {
    await outbox.enqueue({ op: "annotation_delete", bookId: Number(rawId), annotationId: null, clientId: a._clientId, clientTs });
    return true;
  }
  try {
    await transport.request(`/api/annotations/${a.id}?client_ts=${encodeURIComponent(clientTs)}`, { method: "DELETE" });
    return true;
  } catch (err) {
    if (err?.status === 401) return false;
    if (!isTransientError(err)) {
      setSyncStatus(`Could not delete: ${err?.message || "error"}`, { autoClearMs: 4000 });
      return false;
    }
    await outbox.enqueue({ op: "annotation_delete", bookId: Number(rawId), annotationId: a.id, clientId: a._clientId || null, clientTs });
    setSyncStatus("Saved offline — will sync");
    return true;
  }
}

$("#note-del").onclick = async () => {
  const a = noteTarget;
  if (!a) return;
  hideNotePop();
  if (!(await deleteAnnotationOfflineAware(a))) return;
  unindexAnnotation(a);
  readerFormat.removeAnnotation(a);
};
$("#note-save").onclick = async () => {
  const note = $("#note-text").value.trim();
  const tags = ($("#note-tags")?.value || "").trim();
  const shared = !!$("#note-shared")?.checked;
  const clientTs = new Date().toISOString();
  setNoteError("");
  if (noteTarget) {
    if (noteTarget.is_own === false) { hideNotePop(); return; }
    const a = noteTarget;
    const patch = { note, color: noteColor, kind: noteKind, shared, tags };
    $("#note-save").disabled = true;
    try {
      if (a._offlinePending && a._clientId && a.id < 0) {
        await outbox.enqueue({ op: "annotation_update", bookId: Number(rawId), annotationId: null, clientId: a._clientId, clientTs, patch });
        a.note = note; a.color = noteColor; a.kind = noteKind; a.shared = shared ? 1 : 0; a.tags = tags;
        readerFormat.redrawAnnotation(a);
        setSyncStatus("Saved offline — will sync");
        hideNotePop();
        return;
      }
      const updated = await transport.request(`/api/annotations/${a.id}`, {
        method: "PATCH", json: { ...patch, client_ts: clientTs },
      });
      if (!updated) throw new Error("Empty response");
      a.note = updated.note; a.color = updated.color; a.kind = updated.kind; a.shared = updated.shared; a.tags = updated.tags || "";
      readerFormat.redrawAnnotation(a);
      hideNotePop();
    } catch (err) {
      if (err?.status === 401) return;
      if (isTransientError(err)) {
        await outbox.enqueue({ op: "annotation_update", bookId: Number(rawId), annotationId: a.id, clientId: a._clientId || null, clientTs, patch });
        a.note = note; a.color = noteColor; a.kind = noteKind; a.shared = shared ? 1 : 0; a.tags = tags; a._offlinePending = true;
        readerFormat.redrawAnnotation(a);
        setSyncStatus("Saved offline — will sync");
        hideNotePop();
      } else {
        setNoteError(`Could not save note: ${err?.message || "request failed"}`);
      }
    } finally {
      $("#note-save").disabled = false;
    }
    return;
  }
  if (!selCfi) { hideNotePop(); return; }
  const clientId = generateClientId();
  const payload = { cfi: selCfi, text: selText, note, kind: noteKind, color: noteColor, shared, tags };
  $("#note-save").disabled = true;
  try {
    const a = await transport.request(`/api/books/${id}/annotations`, {
      method: "POST", json: { ...payload, client_id: clientId, client_ts: clientTs },
    });
    if (!a) throw new Error("Empty response");
    hideNotePop();
    a.is_own = true;
    indexAnnotation(a);
    readerFormat.drawAnnotation(a);
    hideSelPop(); getActiveSelection()?.removeAllRanges?.();
  } catch (err) {
    if (err?.status === 401) return;
    if (isTransientError(err)) {
      await outbox.enqueue({ op: "annotation_create", bookId: Number(rawId), clientId, clientTs, payload });
      const a = {
        id: tempAnnotationId(clientId),
        _clientId: clientId,
        _offlinePending: true,
        book_id: Number(rawId),
        ...payload,
        shared: shared ? 1 : 0,
        is_own: true,
        created_at: clientTs,
      };
      hideNotePop();
      indexAnnotation(a);
      readerFormat.drawAnnotation(a);
      hideSelPop(); getActiveSelection()?.removeAllRanges?.();
      setSyncStatus("Saved offline — will sync");
    } else {
      setNoteError(`Could not save note: ${err?.message || "request failed"}`);
    }
  } finally {
    $("#note-save").disabled = false;
  }
};

/* tap an existing highlight -> open inline note/color/delete popover */
function onShowAnnotation(e) {
  const a = lookupAnnotation(e.detail.key ?? e.detail.value);
  if (!a) return;
  openNotePop({ anno: a, color: a.color || "yellow", kind: a.kind || "highlight", note: a.note || "" });
}

/* bookmarks: current position only — works for PDFs too if its fake CFI round-trips */
async function toggleBookmark() {
  const cfi = view?.lastLocation?.cfi;
  if (!cfi) return;
  const existing = [...annos.values()].find(a => a.is_own !== false && a.kind === "bookmark" && a.cfi === cfi);
  if (existing) {
    if (!(await deleteAnnotationOfflineAware(existing))) return;
    unindexAnnotation(existing);
    $("#btn-bookmark").classList.remove("active");
  } else {
    const clientId = generateClientId();
    const clientTs = new Date().toISOString();
    const payload = { cfi, text: "", note: "", color: "yellow", kind: "bookmark", shared: false, tags: "" };
    let a = null;
    try {
      a = await transport.request(`/api/books/${id}/annotations`, {
        method: "POST", json: { cfi, kind: "bookmark", client_id: clientId, client_ts: clientTs },
      });
    } catch (err) {
      if (err?.status === 401) return;
      if (!isTransientError(err)) {
        setSyncStatus(`Could not save bookmark: ${err?.message || "error"}`, { autoClearMs: 4000 });
        return;
      }
      await outbox.enqueue({ op: "annotation_create", bookId: Number(rawId), clientId, clientTs, payload });
      a = {
        id: tempAnnotationId(clientId),
        _clientId: clientId,
        _offlinePending: true,
        book_id: Number(rawId),
        ...payload,
        shared: 0,
        created_at: clientTs,
      };
      setSyncStatus("Saved offline — will sync");
    }
    if (!a) return;
    a.is_own = true;
    indexAnnotation(a);
    $("#btn-bookmark").classList.add("active");
  }
}
$("#btn-bookmark").onclick = toggleBookmark;

function syncBookmarkBtn() {
  const cfi = view?.lastLocation?.cfi;
  const on = cfi && [...annos.values()].some(a => a.is_own !== false && a.kind === "bookmark" && a.cfi === cfi);
  $("#btn-bookmark").classList.toggle("active", !!on);
}

/* annotation list popover */
function renderAnnoList() {
  const list = $("#anno-list");
  list.innerHTML = "";
  const items = [...annos.values()].sort((a, b) => a.id - b.id);
  const hasOwn = items.some((a) => a.is_own !== false);
  $("#anno-export").hidden = $("#anno-export-obsidian").hidden = $("#anno-export-json").hidden = !hasOwn;
  if (!items.length) {
    const emptyMsg = !readerFormat.supportsAnnotations && readerFormat.supportsBookmarks
      ? "No bookmarks yet." : "No highlights yet.";
    list.append(Object.assign(document.createElement("div"), { className: "anno-empty", textContent: emptyMsg }));
    return;
  }
  for (const a of items) {
    const row = document.createElement("div");
    row.className = "anno-row";
    row.tabIndex = 0;
    row.setAttribute("role", "button");
    const wrap = document.createElement("div");
    wrap.className = "anno-label-wrap";
    const label = document.createElement("span");
    label.className = "anno-label";
    let txt;
    if (a.kind === "bookmark") {
      const cbzIdx = !readerFormat.supportsAnnotations ? parseCbzPageIndex(a.cfi) : null;
      txt = cbzIdx != null ? `🔖 Page ${cbzIdx + 1}` : "🔖 Bookmark";
    } else {
      txt = a.text || a.note || "Highlight";
    }
    if (a.note && a.text) txt = `${a.text.slice(0, 60)} — ${a.note.slice(0, 60)}`;
    label.textContent = txt;
    wrap.append(label);
    const tagList = (a.tags || "").split(",").map((t) => t.trim()).filter(Boolean);
    if (tagList.length) {
      const tagsBox = document.createElement("div");
      tagsBox.className = "anno-tags";
      for (const t of tagList) {
        const chip = document.createElement("span");
        chip.className = "anno-tag";
        chip.textContent = `#${t}`;
        tagsBox.append(chip);
      }
      wrap.append(tagsBox);
    }
    row.append(wrap);
    if (a.is_own === false && a.username) {
      const badge = document.createElement("span");
      badge.className = "anno-author";
      badge.textContent = a.username;
      row.append(badge);
    }
    if (a.is_own !== false) {
      const del = document.createElement("button");
      del.type = "button"; del.className = "anno-del"; del.textContent = "×"; del.setAttribute("aria-label", "Delete");
      del.onclick = async (e) => {
        e.stopPropagation();
        if (!(await deleteAnnotationOfflineAware(a))) return;
        unindexAnnotation(a);
        readerFormat.removeAnnotation(a);
        renderAnnoList(); syncBookmarkBtn();
      };
      row.append(del);
    }
    const goAnno = () => { Promise.resolve(readerFormat.jumpToAnnotation(a.cfi)).catch(() => {}); $("#anno-panel").hidden = true; };
    row.onclick = goAnno;
    row.onkeydown = (e) => { if (!e.target.closest(".anno-del") && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); goAnno(); } };
    list.append(row);
  }
}
$("#anno-include-shared")?.addEventListener("change", async (e) => {
  includeSharedAnnos = e.target.checked;
  lsSet("reader-anno-shared", includeSharedAnnos ? "1" : "0");
  await loadAnnotations();
  renderAnnoList();
  syncBookmarkBtn();
});
function closePopovers(except) {
  if (except !== "anno") $("#anno-panel").hidden = true;
  if (except !== "type") $("#type-panel").hidden = true;
  if (except !== "toc") $("#toc-panel").hidden = true;
  if (except !== "search" && !$("#search-panel").hidden) closeSearch();
  if (!except) {
    hideNotePop();
    $("#dict-pop").hidden = true;
    $("#ai-passage-pop").hidden = true;
    $("#translate-pop").hidden = true;
    translateAbort?.abort();
    $("#quote-pop").hidden = true;
  }
}
$("#btn-toc").onclick = () => {
  const opening = $("#toc-panel").hidden;
  if (opening) closePopovers("toc");
  $("#toc-panel").hidden = !opening;
};
$("#toc-close").onclick = () => { $("#toc-panel").hidden = true; };
$("#btn-anno").onclick = () => {
  const opening = $("#anno-panel").hidden;
  if (opening) { closePopovers("anno"); renderAnnoList(); }
  $("#anno-panel").hidden = !opening;
};
$("#anno-close").onclick = () => { $("#anno-panel").hidden = true; };
$("#anno-export").onclick = () => open(`/api/annotations/export.md?book_id=${encodeURIComponent(id)}`, "_blank", "noopener,noreferrer");
$("#anno-export-obsidian").onclick = () => open(`/api/annotations/export.md?book_id=${encodeURIComponent(id)}&format=obsidian`, "_blank", "noopener,noreferrer");
$("#anno-export-json").onclick = () => open(`/api/annotations/export.json?book_id=${encodeURIComponent(id)}`, "_blank", "noopener,noreferrer");
if ($("#anno-open-notebook")) {
  $("#anno-open-notebook").href = `/#notebook/highlights?book_id=${encodeURIComponent(id)}`;
}

/* ---- in-book search (delegated to Reader Format adapter) ---- */
let searchGen = 0;
const searchEsc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function closeSearch() {
  searchGen++;
  readerFormat.clearSearch();
  $("#search-panel").hidden = true;
  $("#search-results").innerHTML = "";
  $("#search-input").value = "";
  $("#search-status").textContent = "";
}

async function runSearch() {
  const q = $("#search-input").value.trim();
  if (!q || !view || !readerFormat.supportsSearch) return;
  const gen = ++searchGen;
  readerFormat.clearSearch();
  $("#search-results").innerHTML = "";
  $("#search-status").textContent = "Searching…";
  const results = $("#search-results");
  try {
    const { count, capped } = await readerFormat.search(q, {
      isCancelled: () => searchGen !== gen,
      onProgress: (p) => {
        if (searchGen !== gen) return;
        $("#search-status").textContent = `Searching… ${Math.round(p * 100)}%`;
      },
      onResult: ({ label, pre, match, post, goTo }) => {
        if (searchGen !== gen) return;
        const row = document.createElement("button");
        row.type = "button"; row.className = "search-row";
        row.innerHTML = (label ? `<span class="search-label">${searchEsc(label)}</span>` : "") +
          `<span class="search-excerpt">${searchEsc(pre)}<mark>${searchEsc(match)}</mark>${searchEsc(post)}</span>`;
        row.onclick = () => { Promise.resolve(goTo?.()).catch(() => {}); };
        results.append(row);
      },
    });
    if (searchGen !== gen) return;
    $("#search-status").textContent = capped
      ? "200+ results (showing first 200)"
      : `${count} result${count === 1 ? "" : "s"}`;
  } catch {
    if (searchGen === gen) $("#search-status").textContent = "Search failed";
  }
}

$("#btn-search").onclick = () => {
  const panel = $("#search-panel");
  if (panel.hidden) { closePopovers("search"); panel.hidden = false; $("#search-input").focus(); }
  else closeSearch();
};
$("#search-close").onclick = closeSearch;
$("#search-input").onkeydown = (e) => {
  if (e.key === "Enter") runSearch();
  if (e.key === "Escape") closeSearch();
};
$("#search-go").onclick = runSearch;

/* ---- read aloud (TTS: reflow + PDF; speak per sentence with Neural lookahead) ---- */
const NEURAL_LOOKAHEAD = 2;
let tts = null, ttsOn = false, ttsVoice = null, ttsGen = 0, ttsLastDoc = null;
let neuralTtsAvailable = false, ttsAudio = null, ttsAbort = null, ttsObjectUrl = null, ttsPaused = false, ttsLastSsml = "";
let neuralQueue = [], neuralSectionDone = false, neuralPrefetching = false;
let pdfTts = null;  // { pageIndex, chunks, chunkIdx }
const neuralTtsActive = () => neuralTtsAvailable && !!$("#tts-neural")?.checked;

function splitTextIntoSentences(text, maxLen = 400) {
  const clean = String(text || "").replace(/\s+/g, " ").trim();
  if (!clean) return [];
  const raw = clean.split(/(?<=[.!?…])\s+/).map((s) => s.trim()).filter(Boolean);
  const out = [];
  for (const part of raw) {
    if (part.length <= maxLen) { out.push(part); continue; }
    let rest = part;
    while (rest.length > maxLen) {
      const slice = rest.slice(0, maxLen);
      const sp = slice.lastIndexOf(" ");
      const cut = sp >= Math.floor(maxLen * 0.4) ? sp : maxLen;
      out.push(rest.slice(0, cut).trim());
      rest = rest.slice(cut).trim();
    }
    if (rest) out.push(rest);
  }
  return out;
}

function ssmlToText(ssml) {
  if (!ssml) return "";
  return new DOMParser().parseFromString(ssml, "application/xml")
    .documentElement.textContent.replace(/\s+/g, " ").trim();
}

function currentPdfPageIndex() {
  const idx = view?.renderer?.index;
  if (typeof idx === "number" && idx >= 0) return idx;
  const parsed = parseInt($("#page-jump")?.value || "1", 10);
  return Number.isFinite(parsed) && parsed >= 1 ? parsed - 1 : 0;
}

function clearNeuralQueue() {
  for (const item of neuralQueue) {
    try { item.controller?.abort(); } catch {}
  }
  neuralQueue = [];
  neuralSectionDone = false;
  neuralPrefetching = false;
}

function refreshNeuralQueueAudio() {
  const pending = neuralQueue.splice(0);
  for (const item of pending) {
    try { item.controller?.abort(); } catch {}
    enqueueNeuralItem({
      text: item.text,
      ssml: item.ssml,
      range: item.range,
      pageIndex: item.pageIndex,
      alreadyHighlighted: item.alreadyHighlighted,
    });
  }
}

async function initNeuralTts() {
  try {
    const cfg = await transport.request("/api/tts/config");
    if (!cfg?.enabled) return;
    neuralTtsAvailable = true;
    const sel = $("#tts-neural-voice");
    if (sel) {
      sel.innerHTML = "";
      for (const v of (cfg.voices || ["alloy"])) {
        const opt = document.createElement("option");
        opt.value = v; opt.textContent = v;
        sel.append(opt);
      }
      const savedV = lsGet("reader-tts-neural-voice") || cfg.voice || "alloy";
      sel.value = [...sel.options].some((o) => o.value === savedV) ? savedV : (cfg.voice || "alloy");
    }
    if ($("#tts-neural")) $("#tts-neural").checked = lsGet("reader-tts-neural") === "1";
    if ($("#tts-neural-wrap")) $("#tts-neural-wrap").hidden = false;
    if ($("#tts-neural-voice-wrap")) $("#tts-neural-voice-wrap").hidden = false;
  } catch {}
}
initNeuralTts();

$("#tts-neural")?.addEventListener("change", (e) => {
  lsSet("reader-tts-neural", e.target.checked ? "1" : "0");
  if (ttsOn || ttsAudio || ttsPaused) ttsStop();
});
$("#tts-neural-voice")?.addEventListener("change", (e) => {
  lsSet("reader-tts-neural-voice", e.target.value);
  if (ttsOn && neuralTtsActive()) refreshNeuralQueueAudio();
});

function populateVoices() {
  if (typeof speechSynthesis === "undefined") return;
  const sel = $("#tts-voice");
  if (!sel) return;
  const voices = speechSynthesis.getVoices();
  const saved = lsGet("reader-tts-voice") || "";
  sel.innerHTML = '<option value="">System default</option>';
  for (const v of voices) {
    const opt = document.createElement("option");
    opt.value = v.voiceURI;
    opt.textContent = `${v.name} (${v.lang})`;
    if (v.voiceURI === saved) opt.selected = true;
    sel.append(opt);
  }
  ttsVoice = voices.find((v) => v.voiceURI === saved) || voices.find((v) => v.default) || voices[0] || null;
}
// Chrome loads voices asynchronously — prime them on first user gesture
if (typeof speechSynthesis !== "undefined") {
  populateVoices();
  speechSynthesis.onvoiceschanged = () => { ttsVoice = null; populateVoices(); };
}

let ttsRateRefreshTimer = null;

function ttsStop() {
  ttsGen++; ttsLastDoc = null; ttsPaused = false; ttsLastSsml = "";
  clearTimeout(ttsRateRefreshTimer);
  ttsRateRefreshTimer = null;
  ttsAbort?.abort(); ttsAbort = null;
  clearNeuralQueue();
  pdfTts = null;
  if (ttsAudio) {
    ttsAudio.pause();
    ttsAudio.onended = null;
    ttsAudio.onerror = null;
    ttsAudio = null;
  }
  if (ttsObjectUrl) {
    URL.revokeObjectURL(ttsObjectUrl);
    ttsObjectUrl = null;
  }
  if (typeof speechSynthesis !== "undefined") speechSynthesis.cancel();
  tts = null; ttsOn = false;
  clearTimeout(speakSSML.watchdog);
  try {
    const { overlayer } = view.renderer.getContents()[0];
    overlayer?.remove("tts-current");
  } catch {}
  $("#btn-tts").textContent = "▶";
  $("#btn-tts").setAttribute("aria-label", "Read aloud");
  $("#btn-tts-stop").hidden = true;
}

function ttsHighlight(range) {  // sentence-level outline via the section overlayer
  try {
    const { overlayer } = view.renderer.getContents()[0];
    if (!overlayer) return;
    overlayer.remove("tts-current");
    overlayer.add("tts-current", range, Overlayer.outline, { color: getComputedStyle(document.body).getPropertyValue("--accent").trim() || "#7C2D2D" });
  } catch {}
}

async function fetchNeuralBlob(text, signal) {
  const rate = +(lsGet("reader-tts-rate") || 1);
  const voice = $("#tts-neural-voice")?.value || "";
  const r = await transport.fetchRaw("/api/tts", {
    method: "POST",
    signal,
    json: { text: text.slice(0, 2000), voice, speed: Math.min(2, Math.max(0.5, rate)) },
  });
  if (!r.ok) {
    const err = await r.json().catch(() => ({}));
    throw new Error(err.detail || `HTTP ${r.status}`);
  }
  return r.blob();
}

function enqueueNeuralItem(item) {
  const controller = new AbortController();
  const entry = {
    ...item,
    controller,
    blobPromise: fetchNeuralBlob(item.text, controller.signal),
  };
  // Prevent unhandled rejection if aborted or failed before play() awaits it
  entry.blobPromise.catch(() => {});
  neuralQueue.push(entry);
  return entry;
}

async function pullNextPdfItem(gen) {
  if (!pdfTts || !view?.book?.getPageText) return null;
  const total = view.book.sections?.length || 0;
  while (pdfTts && pdfTts.pageIndex < total) {
    if (gen !== ttsGen) return null;
    if (pdfTts.chunkIdx < pdfTts.chunks.length) {
      const text = pdfTts.chunks[pdfTts.chunkIdx++];
      return { text, range: null, pageIndex: pdfTts.pageIndex, alreadyHighlighted: false };
    }
    const raw = await view.book.getPageText(pdfTts.pageIndex).catch(() => "");
    if (!pdfTts || gen !== ttsGen) return null;
    const chunks = splitTextIntoSentences(raw);
    if (chunks.length) {
      pdfTts.chunks = chunks;
      pdfTts.chunkIdx = 1;
      return { text: chunks[0], range: null, pageIndex: pdfTts.pageIndex, alreadyHighlighted: false };
    }
    pdfTts.pageIndex++;
    pdfTts.chunks = [];
    pdfTts.chunkIdx = 0;
  }
  return null;
}

function pullNextReflowItem(shouldHighlight) {
  if (!tts) return null;
  for (let i = 0; i < 16; i++) {
    const ssml = tts.next(false, shouldHighlight);
    if (!ssml) return null;
    const text = ssmlToText(ssml);
    if (text) return { text, ssml, range: tts.currentRange, pageIndex: null, alreadyHighlighted: shouldHighlight };
  }
  return null;
}

async function fillNeuralPrefetch(gen) {
  if (neuralPrefetching || !ttsOn || gen !== ttsGen || neuralSectionDone) return;
  neuralPrefetching = true;
  try {
    while (ttsOn && gen === ttsGen && !neuralSectionDone && neuralQueue.length < NEURAL_LOOKAHEAD) {
      const next = readerFormat.isPdf
        ? await pullNextPdfItem(gen)
        : pullNextReflowItem(false);
      if (!ttsOn || gen !== ttsGen) return;
      if (!next) {
        neuralSectionDone = true;
        break;
      }
      enqueueNeuralItem(next);
    }
  } finally {
    neuralPrefetching = false;
  }
}

async function playNeuralEntry(entry, gen) {
  ttsAbort = entry.controller;
  if (entry.range && !entry.alreadyHighlighted) {
    try { tts?.highlight?.(entry.range.cloneRange()); } catch {}
  }
  if (entry.pageIndex != null && entry.pageIndex !== currentPdfPageIndex()) {
    view?.goTo?.({ index: entry.pageIndex }).catch(() => {});
  }
  // Immediately start prefetching the next 1–2 sentences while current audio loads/plays
  fillNeuralPrefetch(gen);
  try {
    const blob = await entry.blobPromise;
    if (!ttsOn || gen !== ttsGen) return;
    if (ttsObjectUrl) URL.revokeObjectURL(ttsObjectUrl);
    ttsObjectUrl = URL.createObjectURL(blob);
    const audio = new Audio(ttsObjectUrl);
    ttsAudio = audio;
    const curAudio = audio;
    audio.onended = () => {
      if (ttsAudio === curAudio) ttsAudio = null;
      if (ttsObjectUrl) { URL.revokeObjectURL(ttsObjectUrl); ttsObjectUrl = null; }
      if (ttsOn && gen === ttsGen && ttsAudio === null) ttsUtterNext();
    };
    audio.onerror = () => {
      if (ttsAudio === curAudio) ttsShowError("Neural TTS audio playback failed.");
    };
    await audio.play();
  } catch (e) {
    if (e?.name === "AbortError" || e?.status === 401 || gen !== ttsGen) return;
    ttsShowError(`Neural TTS failed: ${e.message}`);
  }
}

async function speakSSMLNeural(text, gen, { range = null, pageIndex = null, alreadyHighlighted = false } = {}) {
  clearNeuralQueue();
  const entry = enqueueNeuralItem({ text, range, pageIndex, alreadyHighlighted });
  neuralQueue.shift();
  await playNeuralEntry(entry, gen);
}

function speakTextWebSpeech(text, { pageIndex = null } = {}) {
  if (!ttsOn || !text) { ttsUtterNext(); return; }
  if (pageIndex != null && pageIndex !== currentPdfPageIndex()) {
    view?.goTo?.({ index: pageIndex }).catch(() => {});
  }
  const u = new SpeechSynthesisUtterance(text);
  u.rate = +(lsGet("reader-tts-rate") || 1);
  // Chrome populates getVoices() async — speak voiceless (platform default)
  // rather than blocking on an empty list; only hard-fail if the engine
  // itself errors (see onerror).
  if (!ttsVoice) {
    const voices = speechSynthesis.getVoices();
    ttsVoice = voices.find(v => v.default) || voices[0] || null;
  }
  if (ttsVoice) u.voice = ttsVoice;
  u.onend = () => ttsUtterNext();
  u.onerror = (e) => {
    if (e.error === "interrupted" || e.error === "canceled") return;  // our own stop
    ttsShowError(`Speech failed (${e.error}). Try another browser if it repeats.`);
  };
  // some engines silently no-op (no voices, blocked audio) with NO event fired:
  // if neither speaking nor pending 5s after speak(), nothing will ever sound
  clearTimeout(speakSSML.watchdog);
  speakSSML.watchdog = setTimeout(() => {
    if (ttsOn && !speechSynthesis.speaking && !speechSynthesis.pending)
      ttsShowError("Speech isn't starting — this browser has no working TTS engine. Try Safari or Chrome with system voices installed.");
  }, 5000);
  speechSynthesis.speak(u);
}

function speakSSML(ssml, { range = null, alreadyHighlighted = false } = {}) {
  if (!ttsOn || !ssml) return;  // section done — onend chain advances the book
  ttsLastSsml = ssml;
  const text = ssmlToText(ssml);
  if (!text) { ttsUtterNext(); return; }
  if (neuralTtsActive()) {
    speakSSMLNeural(text, ttsGen, { range: range ?? tts?.currentRange ?? null, alreadyHighlighted });
    return;
  }
  speakTextWebSpeech(text);
}

function ttsShowError(msg) {
  ttsStop();
  clearTimeout(speakSSML.watchdog);
  const el = document.createElement("div");
  el.className = "tts-error";
  el.textContent = msg;
  el.onclick = () => el.remove();
  $("#viewer").append(el);
  setTimeout(() => el.remove(), 8000);
}

async function ttsUtterNext() {
  if (!ttsOn) return;
  clearTimeout(speakSSML.watchdog);  // section advance may take >5s — not a failure
  const gen = ttsGen;
  if (neuralTtsActive()) {
    ttsPaused = false;
    if (neuralQueue.length) {
      const entry = neuralQueue.shift();
      await playNeuralEntry(entry, gen);
      return;
    }
    if (readerFormat.isPdf) {
      const next = await pullNextPdfItem(gen);
      if (!ttsOn || gen !== ttsGen) return;
      if (!next) { ttsStop(); return; }
      const entry = enqueueNeuralItem(next);
      neuralQueue.shift();
      await playNeuralEntry(entry, gen);
      return;
    }
    if (!tts) return;
    if (neuralSectionDone) {
      neuralSectionDone = false;
      ttsLastDoc = view.renderer.getContents?.()[0]?.doc || null;
      view.next().then(() => ttsReinit(gen)).catch(() => ttsStop());
      return;
    }
    const next = pullNextReflowItem(true);
    if (!next) {
      ttsLastDoc = view.renderer.getContents?.()[0]?.doc || null;
      view.next().then(() => ttsReinit(gen)).catch(() => ttsStop());
      return;
    }
    ttsLastSsml = next.ssml || "";
    const entry = enqueueNeuralItem(next);
    neuralQueue.shift();
    await playNeuralEntry(entry, gen);
    return;
  }
  if (readerFormat.isPdf) {
    const next = await pullNextPdfItem(gen);
    if (!ttsOn || gen !== ttsGen) return;
    if (!next) { ttsStop(); return; }
    speakTextWebSpeech(next.text, { pageIndex: next.pageIndex });
    return;
  }
  if (!tts) return;
  const paused = typeof speechSynthesis !== "undefined" && speechSynthesis.paused;
  const ssml = tts.next(paused, true);
  if (!ssml) {  // fragment list done — try the next section
    ttsLastDoc = view.renderer.getContents?.()[0]?.doc || null;
    view.next().then(() => ttsReinit(gen)).catch(() => ttsStop());
    return;
  }
  if (paused && typeof speechSynthesis !== "undefined") speechSynthesis.resume();
  ttsPaused = false;
  speakSSML(ssml, { range: tts.currentRange, alreadyHighlighted: true });
}

async function ttsReinit(gen = ttsGen, { fromCurrent = false } = {}) {  // rebuild for the section that just opened
  if (!ttsOn || !view || gen !== ttsGen) return;
  if (readerFormat.isPdf) {
    clearNeuralQueue();
    pdfTts = { pageIndex: currentPdfPageIndex(), chunks: [], chunkIdx: 0 };
    await ttsUtterNext();
    return;
  }
  await new Promise(r => setTimeout(r, 300));  // let the renderer settle
  if (!ttsOn || !view || gen !== ttsGen) return;
  const curDoc = view.renderer.getContents?.()[0]?.doc || null;
  if (ttsLastDoc !== null && curDoc === ttsLastDoc) { ttsStop(); return; }  // end of book
  ttsLastDoc = null;
  clearNeuralQueue();
  await view.initTTS("sentence", ttsHighlight).catch(() => {});
  if (!ttsOn || !view || gen !== ttsGen) return;
  tts = view.tts;
  if (tts && ttsOn) {
    let ssml;
    const locRange = fromCurrent ? view.lastLocation?.range : null;
    if (locRange && curDoc && locRange.commonAncestorContainer?.ownerDocument === curDoc) {
      try { ssml = tts.from(locRange); } catch { ssml = null; }
    }
    if (!ssml) ssml = tts.start();
    if (ssml) speakSSML(ssml, { range: tts.currentRange, alreadyHighlighted: true });
    else ttsUtterNext();
  }
  else if (ttsOn) ttsStop();
}

$("#btn-tts").onclick = async () => {
  if (view.isFixedLayout && !readerFormat.isPdf) return;
  if (neuralTtsActive()) {
    if (ttsOn) {
      ttsGen++;
      if (ttsAudio && !ttsAudio.paused) ttsAudio.pause();
      else ttsAbort?.abort();
      ttsPaused = true;
      ttsOn = false;
      $("#btn-tts").textContent = "▶";
      $("#btn-tts").setAttribute("aria-label", "Resume reading");
      return;
    }
    if (ttsPaused && (tts || pdfTts)) {
      ttsPaused = false;
      ttsOn = true;
      $("#btn-tts").textContent = "⏸";
      $("#btn-tts").setAttribute("aria-label", "Pause reading");
      if (ttsAudio) { ttsAudio.play().catch(() => ttsUtterNext()); fillNeuralPrefetch(ttsGen); }
      else if (ttsLastSsml) { speakSSML(ttsLastSsml); }
      else { ttsUtterNext(); }
      return;
    }
    const gen = ++ttsGen;
    ttsLastDoc = null;
    ttsPaused = false;
    ttsOn = true;
    $("#btn-tts").textContent = "⏸";
    $("#btn-tts").setAttribute("aria-label", "Pause reading");
    $("#btn-tts-stop").hidden = false;
    await ttsReinit(gen, { fromCurrent: true });
    return;
  }
  if (typeof speechSynthesis === "undefined") return;
  if (ttsOn) {
    ttsGen++;
    speechSynthesis.pause();
    ttsOn = false;
    $("#btn-tts").textContent = "▶";
    $("#btn-tts").setAttribute("aria-label", "Resume reading");
    return;
  }  // pause keeps the fragment position
  if (speechSynthesis.paused && (tts || pdfTts)) {
    speechSynthesis.resume();
    ttsOn = true;
    $("#btn-tts").textContent = "⏸";
    $("#btn-tts").setAttribute("aria-label", "Pause reading");
    return;
  }
  speechSynthesis.cancel();  // flush any stale queue before speaking
  // speak a zero-length utterance inside the click's user-activation window:
  // iOS Safari requires activation for speechSynthesis, and our await chain
  // (initTTS import + settle) loses it before the first real speak()
  const gen = ++ttsGen;
  ttsLastDoc = null;
  ttsOn = true;
  $("#btn-tts").textContent = "⏸";
  $("#btn-tts").setAttribute("aria-label", "Pause reading");
  $("#btn-tts-stop").hidden = false;
  try { speechSynthesis.speak(new SpeechSynthesisUtterance(" ")); } catch {}
  await ttsReinit(gen, { fromCurrent: true });
};

$("#btn-tts-stop").onclick = ttsStop;

/* ---- seek slider ---- */
const seek = $("#seek");
let seeking = false, seekTimer = null;
seek.addEventListener("pointerdown", () => { seeking = true; });
seek.addEventListener("pointerup", () => { seeking = false; });
seek.addEventListener("input", () => {
  if (!view) return;
  clearTimeout(seekTimer);
  seekTimer = setTimeout(() => view.goToFraction(seek.value / 1000), 150);
});

async function openFoliate(file) {
  await import("/foliate-js/view.js");  // side-effect: defines <foliate-view>
  ({ Overlayer } = await import("/foliate-js/overlayer.js"));
  view = document.createElement("foliate-view");
  $("#viewer").prepend(view);
  await view.open(file);
  readerFormat = createReaderFormat({
    ext: book.ext,
    isFixedLayout: view.isFixedLayout,
    view,
    Overlayer,
    getAnnotations: () => [...annos.values()],
    getAnnotationByValue: (v) => lookupAnnotation(v),
    onOpenAnnotation: (a) => openNotePop({
      anno: a,
      color: a.color || "yellow",
      kind: a.kind || "highlight",
      note: a.note || "",
    }),
  });
  $("#fixed-controls").hidden = !view.isFixedLayout;
  $("#cbz-rtl-wrap").hidden = book.ext !== "cbz";
  if (view.isFixedLayout) {
    $("#fixed-zoom").value = lsGet("reader-fixed-zoom") || "";
    $("#page-total").textContent = `/ ${view.book.sections.length}`;
    $("#page-jump").max = String(view.book.sections.length);
  }
  applyCbzRtl();
  applyStyles();
  applyLayout();
  $("#zone-left").hidden = $("#zone-center").hidden = $("#zone-right").hidden = false;
  $("#type-wrap").hidden = view.isFixedLayout && !readerFormat.isPdf;  // PDF keeps layout + TTS + profile status
  document.querySelectorAll("#type-panel .reflow-only").forEach((el) => { el.hidden = view.isFixedLayout; });
  $("#btn-search").hidden = !readerFormat.supportsSearch;  // reflow + PDF text search (CBZ hidden)
  $("#btn-tts").hidden = view.isFixedLayout && !readerFormat.isPdf;  // TTS supports reflow + PDF (CBZ hidden)
  $("#btn-tts-stop").hidden = true;  // shown only while TTS is active
  if (!readerFormat.supportsAnnotations && readerFormat.supportsBookmarks) {
    const headLabel = $("#anno-head span");
    if (headLabel) headLabel.textContent = "Bookmarks";
  }

  // TOC (EPUB nav + PDF outline both land here; drawer + hidden synced select)
  const toc = view.book.toc || [];
  if (toc.length) {
    const sel = $("#toc");
    $("#btn-toc").hidden = false;
    const list = $("#toc-list");
    list.innerHTML = "";
    const add = (items, depth = 0) => {
      for (const item of items) {
        const opt = document.createElement("option");
        opt.textContent = " ".repeat(depth * 2) + (item.label?.trim() || "—");
        opt.value = item.href;
        sel.append(opt);

        const row = document.createElement("button");
        row.type = "button";
        row.className = "toc-item";
        row.dataset.href = item.href;
        row.style.paddingLeft = `${12 + depth * 14}px`;
        row.textContent = item.label?.trim() || "—";
        row.onclick = () => { view.goTo(item.href).catch(() => {}); $("#toc-panel").hidden = true; };
        list.append(row);

        if (item.subitems) add(item.subitems, depth + 1);
      }
    };
    add(toc);
    sel.onchange = () => view.goTo(sel.value);
  }

  // segmented seek bar: chapter ticks (same data foliate's own reader uses)
  const ticks = $("#ticks");
  for (const f of view.getSectionFractions()) {
    if (f <= 0 || f >= 1) continue;
    const t = document.createElement("div");
    t.className = "tick";
    t.style.left = `${f * 100}%`;
    ticks.append(t);
  }

  view.addEventListener("relocate", (e) => {
    const { cfi, fraction, location, section, tocItem, pageItem } = e.detail;
    const pct = Math.round((fraction ?? 0) * 100);
    progress.recordLocation({ cfi, pct });
    const chap = tocItem?.label?.trim() || "";
    if (view.isFixedLayout) {
      $("#progress").textContent = `Page ${section.current + 1} of ${section.total}`;
      $("#reading-now").textContent = `Page ${section.current + 1} of ${section.total}`;
    } else {
      // Kindle-style: "Page N of M" when the book ships a page list, else percent
      $("#progress").textContent = pageItem?.label ? `Page ${pageItem.label}` : `${pct}%`;
      $("#reading-now").textContent =
        `${chap ? chap + " · " : ""}${pct}%${pageItem?.label ? ` · Page ${pageItem.label}` : ""}`;
    }
    $("#section-label").textContent = tocItem?.label?.trim() || "";
    const sel = $("#toc");
    if (tocItem?.href) {
      if (!sel.hidden && [...sel.options].some(o => o.value === tocItem.href)) sel.value = tocItem.href;
      $("#toc-list").querySelectorAll(".toc-item").forEach((el) =>
        el.classList.toggle("active", el.dataset.href === tocItem.href));
    }
    if (view.isFixedLayout) {
      $("#page-jump").value = String(section.current + 1);
      $("#page-total").textContent = `/ ${section.total}`;
    }
    if (!seeking) seek.value = Math.round((fraction ?? 0) * 1000);
    if ($("#loading")) {  // first relocate — book is readable: drop into Kindle-style immersion
      $("#loading").remove();
      document.body.classList.add("chrome-hidden");
    }
    if (view.isFixedLayout)  // warm the next page's byte ranges + render cache
      view.book.sections[section.current + 1]?.load?.().catch(() => {});
    syncBookmarkBtn();
  });

  // annotation wiring: draw HOW (colors), re-draw when a section's overlay is
  // (re)created (annotations only render in the open section), tap -> manage
  view.addEventListener("draw-annotation", (e) => readerFormat.handleDrawAnnotationEvent(e.detail));
  view.addEventListener("create-overlay", () => {
    const ordered = [...annos.values()].sort((a, b) => Number(a.is_own !== false) - Number(b.is_own !== false));
    readerFormat.handleCreateOverlay(ordered);
  });
  view.addEventListener("show-annotation", onShowAnnotation);
  view.addEventListener("external-link", (e) => {
    if (!/^https?:\/\//i.test(e.detail?.href_ || "")) e.preventDefault();
  });
  view.addEventListener("load", ({ detail }) => {  // per-section selection watching
    detail.doc.addEventListener("selectionchange", onDocSelection);
    for (const ev of ["pointerdown", "keydown", "wheel", "touchstart"]) {
      detail.doc.addEventListener(ev, () => progress.recordActivity(), { passive: true });
    }
    readerFormat.onSectionLoad(detail.doc, detail.index);
  });

  await drainOutboxAndRefresh();
  await loadAnnotations();

  // resume at the NEWER position (server syncs across devices, local wins when
  // the last sync failed); offset re-anchors the local clock to the server's
  const cfi = progress.resolveResume({ progressCfi: book.progress_cfi, progressAt: book.progress_at });
  if (targetCfi) {
    progress.beginDeepLink();
    let jumped = false;
    try {
      ({ jumped } = await readerFormat.openAtDeepLink(targetCfi, cfi));
    } finally {
      progress.endDeepLink({ jumped });
      try { history.replaceState(null, "", `/reader.html?id=${encodeURIComponent(rawId)}`); } catch {}
    }
    if (!jumped && !cfi) await view.goToTextStart?.();
  } else {
    await view.init({ lastLocation: cfi });
    if (!cfi) await view.goToTextStart?.();  // brand-new book: no position anywhere
  }
}

addEventListener("pagehide", () => { progress.setActive(false); progress.flush(); });
document.addEventListener("visibilitychange", () => {
  progress.setActive(!document.hidden);
});
for (const ev of ["pointerdown", "keydown", "wheel", "touchstart"]) {
  addEventListener(ev, () => progress.recordActivity(), { passive: true });
}

// One Range-backed pseudo-File for EVERY format. foliate/pdf.js/zip.js all
// consume only {size, slice(a,b).arrayBuffer()} (zip.js's BlobReader does
// `blob.slice(e,n).arrayBuffer()`), so EPUBs are no longer downloaded whole —
// zip.js reads the zip tail + entry headers via Range, and pages/images load
// per-entry. pdf.js behaves the same (that is how the PDF path always worked).
// A proxy that strips Range (200 instead of 206) is handled by memoizing the
// full body once and slicing from memory — the pre-existing fallback.
function makeStreamingFile(fileUrl, headers, name, size) {
  let fullBody = null
  const file = {
    size,
    name,
    // full fetch; also marks this object as a File for makeBook()
    arrayBuffer: () => transport.fetchRaw(fileUrl, { headers }).then(r => r.arrayBuffer()),
    slice: (begin = 0, end = size) => ({
      arrayBuffer: () => {
        end = Math.min(end ?? size, size)  // never request past EOF (416)
        if (fullBody) return Promise.resolve(fullBody.slice(begin, end))
        const get = () => transport.fetchRaw(fileUrl, { headers: { ...headers, Range: `bytes=${begin}-${end - 1}` } })
          .then(r => r.arrayBuffer().then(buf => {
            if (r.status !== 206) {  // Range stripped — body IS the whole file
              fullBody = buf
              file.size = buf.byteLength  // re-derive before consumers validate offsets
              return buf.slice(begin, end)
            }
            return buf
          }))
        // one retry: transient mobile drops fail a single small range, not the book
        return get().catch(e => { if (e.name !== "TypeError") throw e; return get() })
      },
    }),
  }
  return file
}

function showOpenError(e) {
  const el = document.getElementById("loading")
  if (!el) return
  el.textContent = `Failed to open book — ${e.message}`
  const hint = document.createElement("div")
  hint.textContent = "Check your connection, then tap to retry."
  hint.style.cssText = "cursor:pointer;text-decoration:underline"
  hint.onclick = () => location.reload()
  el.append(hint)
}

const isPdf = book.ext === "pdf"
// reader=1 → server prefers its linearized derivative (built lazily, once);
// ignored for non-PDF. The derivative's byte length can differ from books.size
// (the original's) — pdf.js validates slices against the declared size, so the
// PDF path probes the real one. Non-PDF has no derivative: book.size is exact.
const fileUrl = offlineFileUrl({ id, ext: book.ext })
// first open of a non-warmed PDF pays a one-time server linearize — say so
const prepTimer = isPdf ? setTimeout(() => {
  const sub = document.getElementById("load-sub")
  if (sub) sub.textContent = "Preparing optimized layout…"
}, 2000) : null
try {
  let size = book.size || 0
  if (isPdf) {
    // If a proxy strips Range we get 200 here; the true size then only surfaces
    // with the body — handled inside makeStreamingFile via the fullBody fallback.
    const probe = await transport.fetchRaw(fileUrl, { headers: { ...headers, Range: "bytes=0-0" } })
    size = Number((probe.headers.get("content-range") || "").split("/")[1]) || size
  }
  if (!size) throw new Error("book file is empty")
  await openFoliate(makeStreamingFile(fileUrl, headers, `${book.title || "book"}.${book.ext}`, size))
} catch (e) {
  if (e?.status !== 401) showOpenError(e)
} finally {
  if (prepTimer) clearTimeout(prepTimer)
}

/* ---- controls ---- */
const themeLabel = (t) => t[0].toUpperCase() + t.slice(1);
const isCbzRtl = () => book.ext === "cbz" && lsGet("reader-cbz-rtl") === "1";
function applyCbzRtl() {
  if (book.ext !== "cbz") return;
  const rtl = lsGet("reader-cbz-rtl") === "1";
  if ($("#cbz-rtl")) $("#cbz-rtl").checked = rtl;
  if (view?.book) view.book.dir = rtl ? "rtl" : "ltr";
  if (view?.renderer) {
    if (rtl) view.renderer.setAttribute("rtl", "true");
    else view.renderer.removeAttribute("rtl");
  }
}

$("#theme-cycle").textContent = themeLabel(settings.theme);
$("#theme-cycle").onclick = (e) => {
  const next = THEMES[(THEMES.indexOf(settings.theme) + 1) % THEMES.length];
  put("theme", next);
  e.target.textContent = themeLabel(next);
  applySettings();
  syncThemeColor();
  saveFormatProfile();
};

$("#type-btn").onclick = () => {
  const opening = $("#type-panel").hidden;
  if (opening) closePopovers("type");
  $("#type-panel").hidden = !opening;
};
$("#font-family").value = settings["font-family"];
$("#font-family").onchange = (e) => { put("font-family", e.target.value); applyStyles(); saveFormatProfile(); };
$("#font-inc").onclick = () => { fontPx = Math.min(fontPx + 1, 28); lsSet("reader-font", fontPx); applyStyles(); saveFormatProfile(); };
$("#font-dec").onclick = () => { fontPx = Math.max(fontPx - 1, 11); lsSet("reader-font", fontPx); applyStyles(); saveFormatProfile(); };
$("#line-height").value = settings.lineheight;
$("#line-height").onchange = (e) => { put("lineheight", e.target.value); applyStyles(); saveFormatProfile(); };
$("#align").value = settings.align;
$("#align").onchange = (e) => { put("align", e.target.value); applyStyles(); saveFormatProfile(); };
$("#page-margin").value = settings.margin;
$("#page-margin").onchange = (e) => { put("margin", e.target.value); applyLayout(); saveFormatProfile(); };
$("#flow").value = settings.flow;
$("#flow").onchange = (e) => { put("flow", e.target.value); applyLayout(); saveFormatProfile(); };

const savedRate = +(lsGet("reader-tts-rate") || 1);
$("#tts-rate").value = String(savedRate);
$("#tts-rate-val").textContent = `${savedRate}×`;
$("#tts-rate").oninput = (e) => {
  lsSet("reader-tts-rate", e.target.value);
  $("#tts-rate-val").textContent = `${e.target.value}×`;
  if (ttsOn && neuralTtsActive()) {
    clearTimeout(ttsRateRefreshTimer);
    ttsRateRefreshTimer = setTimeout(() => {
      ttsRateRefreshTimer = null;
      if (ttsOn && neuralTtsActive()) refreshNeuralQueueAudio();
    }, 200);
  }
};
$("#tts-voice").onchange = (e) => {
  lsSet("reader-tts-voice", e.target.value);
  const voices = typeof speechSynthesis !== "undefined" ? speechSynthesis.getVoices() : [];
  ttsVoice = voices.find((v) => v.voiceURI === e.target.value) || null;
};
$("#fixed-zoom").onchange = (e) => {
  lsSet("reader-fixed-zoom", e.target.value);
  applyZoom();
  saveFormatProfile();
};
$("#cbz-rtl").onchange = (e) => {
  lsSet("reader-cbz-rtl", e.target.checked ? "1" : "0");
  applyCbzRtl();
  saveFormatProfile();
};
$("#page-jump").onchange = () => {
  const n = parseInt($("#page-jump").value, 10);
  if (view?.isFixedLayout && n >= 1) view.goTo(Math.min(n - 1, view.book.sections.length - 1)).catch(() => {});
};

$("#prev").onclick = () => view?.prev();
$("#next").onclick = () => view?.next();
$("#zone-left").onclick = () => (isCbzRtl() ? view?.next() : view?.prev());
$("#zone-right").onclick = () => (isCbzRtl() ? view?.prev() : view?.next());
$("#zone-center").onclick = toggleChrome;
document.onkeydown = (e) => {
  if (e.key === "Escape") { closePopovers(); return; }
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.target.closest("input, textarea, select, [contenteditable]")) return;
  if (e.key === "ArrowLeft" || e.key === "PageUp") { isCbzRtl() ? view?.next() : view?.prev(); return; }
  if (e.key === "ArrowRight" || e.key === "PageDown") { isCbzRtl() ? view?.prev() : view?.next(); return; }
  if (e.key === " " && !e.target.closest("button, a")) { e.preventDefault(); e.shiftKey ? view?.prev() : view?.next(); return; }
  if ((e.key === "f" || e.key === "/") && readerFormat.supportsSearch) {
    e.preventDefault(); closePopovers("search"); $("#search-panel").hidden = false; $("#search-input").focus(); return;
  }
  if (e.key === "b") { toggleBookmark(); return; }
  if (e.key === "t" && !$("#btn-toc").hidden) { $("#btn-toc").click(); return; }
  if ((e.key === "+" || e.key === "=") && !view?.isFixedLayout) {
    fontPx = Math.min(fontPx + 1, 28); lsSet("reader-font", fontPx); applyStyles(); saveFormatProfile(); return;
  }
  if (e.key === "-" && !view?.isFixedLayout) {
    fontPx = Math.max(fontPx - 1, 11); lsSet("reader-font", fontPx); applyStyles(); saveFormatProfile();
  }
};
/* swipe */
let touchX = null;
$("#viewer").addEventListener("touchstart", (e) => { touchX = e.touches[0].clientX; }, { passive: true });
$("#viewer").addEventListener("touchend", (e) => {
  if (touchX == null) return;
  const dx = e.changedTouches[0].clientX - touchX;
  if (dx < -48) (isCbzRtl() ? view?.prev() : view?.next());
  else if (dx > 48) (isCbzRtl() ? view?.next() : view?.prev());
  touchX = null;
}, { passive: true });
