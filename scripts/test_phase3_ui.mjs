import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

const appJs = read("web/app.js");
const readerJs = read("web/reader.js");
const indexHtml = read("web/index.html");
const readerHtml = read("web/reader.html");
const appCss = read("web/app.css");
const swJs = read("web/sw.js");

// 1. Zero browser alert(), prompt(), confirm() in web JS
assert.ok(!/\b(alert|prompt|confirm)\s*\(/.test(appJs), "app.js must not call native alert/prompt/confirm");
assert.ok(!/\b(alert|prompt|confirm)\s*\(/.test(readerJs), "reader.js must not call native alert/prompt/confirm");

// 2. App shell Phase 3 UI: toast, detail/editor modal, account tab, hash routing, bulk, sort, AI streaming + safe MD
const utilsJs = read("web/js/utils.js");
const markdownJs = read("web/js/markdown.js");
assert.ok(utilsJs.includes("export function toast(") && indexHtml.includes('id="toast-region" popover="manual"'), "toast system present with popover");
assert.ok(indexHtml.includes('id="shelf-detail-dialog"') && appJs.includes("function openShelfDetail(") && appJs.includes("sdSeq"), "shelf detail/editor dialog wired with seq guard");
assert.ok(indexHtml.includes('id="admin-account"') && appJs.includes("/api/auth/password"), "self-service password form wired");
assert.ok(appJs.includes("function routeFromHash(") && appJs.includes("hashchange"), "URL hash routing wired");
assert.ok(indexHtml.includes('id="bulk-bar"') && appJs.includes("/api/books/bulk"), "bulk select & actions wired");
assert.ok(appJs.includes("last_read:") && indexHtml.includes('id="sort-dir-btn"'), "extended sort options + direction toggle wired");
assert.ok(markdownJs.includes("export function renderMarkdownDOM(") && !appJs.includes("body.innerHTML"), "AI markdown built cleanly with DOM nodes");
assert.ok(appJs.includes("/api/ai/chat/stream") && appJs.includes("AbortController") && appJs.includes("aiStreamGen") && indexHtml.includes('id="ai-clear"'),
  "AI streaming, abort control, gen guard, and clear chat wired");
assert.ok(appJs.includes('e.key === "ArrowDown"') && appJs.includes('el.tabIndex = 0'), "keyboard navigation on menu & tiles wired");

// 3. Reader Phase 3 UI: rich popovers, define, passage AI, TOC drawer, TTS controls, fixed-layout zoom/jump, keyboard map
assert.ok(readerHtml.includes('id="note-pop"') && readerHtml.includes('id="dict-pop"') && readerHtml.includes('id="ai-passage-pop"'),
  "reader rich note/dict/AI popovers present");
assert.ok(readerHtml.includes('id="toc-panel"') && readerJs.includes("openNotePop") && readerJs.includes("/api/define?word="),
  "reader TOC drawer & server-proxied define wired");
assert.ok(readerHtml.includes('id="tts-rate"') && readerHtml.includes('id="tts-voice"') && readerJs.includes("populateVoices"),
  "TTS speed slider & voice selector wired");
assert.ok(readerHtml.includes('id="fixed-controls"') && readerHtml.includes('id="page-jump"'), "PDF/CBZ zoom & page jump wired");
assert.ok(readerJs.includes('PageUp') && readerJs.includes('e.key === " "') && readerJs.includes('e.key === "b"') && readerJs.includes("e.ctrlKey || e.metaKey || e.altKey"),
  "full reader keyboard shortcut map with modifier guard wired");

// 4. Accessibility, night contrast & stamps
assert.ok(appCss.includes("--night-ink-soft: #A8A090"), "night-ink-soft uses distinct secondary contrast");
assert.ok(appCss.includes("@media (pointer: coarse)") && readerHtml.includes("@media (pointer: coarse)"),
  "44px touch targets declared for coarse pointers");
assert.ok(swJs.includes('const VERSION = "bookplate-v7"') && swJs.includes("r.status === 200"), "sw bumped to v7 with status 200 guard");
assert.ok(indexHtml.includes("/app.css?v=16") && indexHtml.includes("/app.js?v=36"), "index.html stamps v16/v36");
assert.ok(readerHtml.includes("/app.css?v=16") && readerHtml.includes("/reader.js?v=25"), "reader.html stamps v16/v25");

console.log("phase3 UI checks passed");
