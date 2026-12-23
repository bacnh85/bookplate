#!/usr/bin/env node
// Structural & behavioral checks for Notebook UI, reader deep-linking, tags, and vocab capture.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const WEB = path.resolve(process.cwd(), "web");
const indexHtml = fs.readFileSync(path.join(WEB, "index.html"), "utf8");
const readerHtml = fs.readFileSync(path.join(WEB, "reader.html"), "utf8");
const readerJs = fs.readFileSync(path.join(WEB, "reader.js"), "utf8");
const appJs = fs.readFileSync(path.join(WEB, "app.js"), "utf8");
const nbJs = fs.readFileSync(path.join(WEB, "js/notebook.js"), "utf8");
const swJs = fs.readFileSync(path.join(WEB, "sw.js"), "utf8");

// 1. Sidebar, Home Daily Review card, Notebook tabs & dialogs in index.html
for (const id of [
  "nav-notebook", "notebook-due-badge", "home-review", "home-review-btn",
  "notebook-view", "nb-pane-highlights", "nb-pane-vocab", "nb-pane-review",
  "nb-import-dialog", "nb-vocab-dialog", "nb-link-dialog",
  "nb-hl-search", "nb-vocab-search", "nb-review-stage", "nb-imp-preview-btn", "nb-imp-confirm",
]) {
  assert.ok(indexHtml.includes(`id="${id}"`), `Missing id="${id}" in web/index.html`);
}
for (const tab of ["highlights", "club", "vocab", "review"]) {
  assert.ok(indexHtml.includes(`data-nb-tab="${tab}"`), `Missing tab ${tab} in web/index.html`);
}

// 2. Reader upgrades: ?cfi=, note tags, + Save to Vocab
for (const id of ["note-tags", "dict-save-vocab", "translate-save-vocab"]) {
  assert.ok(readerHtml.includes(`id="${id}"`), `Missing id="${id}" in web/reader.html`);
}
assert.ok(readerJs.includes('urlParams.get("cfi")'), "reader.js must read ?cfi= deep link");
assert.ok(readerJs.includes("extractContextSentence"), "reader.js must capture context sentence");
assert.ok(readerJs.includes("/api/vocab"), "reader.js must POST to /api/vocab");
assert.ok(readerJs.includes('$("#note-tags")'), "reader.js must wire #note-tags");

// 3. app.js routing & integration
assert.match(appJs, /import \{ initNotebook \} from "\/js\/notebook\.js\?v=\d+"/);
assert.match(appJs, /initNotebook\(\{[\s\S]*?\bconfirmDialog\b[\s\S]*?\}\)/, "app.js must pass confirmDialog into initNotebook");
assert.ok(appJs.includes('notebook: "#notebook-view"'));
assert.ok(appJs.includes("encodeURIComponent(cfi)"));
assert.ok(appJs.includes("notebook.loadHomeReview()"));
assert.ok(appJs.includes("notebook.refreshDueBadge()"));

// 4. notebook.js exports and endpoints
assert.ok(nbJs.includes("export function initNotebook("));
assert.match(nbJs, /export function initNotebook\(\{[^}]*\bconfirmDialog\b[^}]*\}\)/, "notebook.js must accept confirmDialog port");
assert.ok(!/\bconfirm\s*\(/.test(nbJs), "notebook.js must not call native confirm()");
assert.ok(nbJs.includes('await confirmDialog("Delete this highlight?"'), "notebook.js must use confirmDialog for highlight deletion");
assert.ok(nbJs.includes('await confirmDialog(`Delete "${v.word}"?`'), "notebook.js must use confirmDialog for vocab deletion");
for (const ep of [
  "/api/notebook/highlights", "/api/notebook/tags", "/api/notebook/link",
  "/api/notebook/export", "/api/vocab", "/api/vocab/export",
  "/api/review/today", "/api/review/submit", "/api/review/settings",
  "/api/notebook/import/",
]) {
  assert.ok(nbJs.includes(ep), `notebook.js missing endpoint ${ep}`);
}

// 5. Service worker caches shell module and bypasses notebook/vocab/review APIs
assert.ok(swJs.includes('"/js/notebook.js"'), "sw.js SHELL must include /js/notebook.js");
assert.ok(swJs.includes("notebook|vocab|review"), "sw.js must exclude notebook/vocab/review from API cache");

import { parsePdfCfi } from "../web/js/utils.js";

// 6. Code-review regression guards (race guards, stale file reset, double-submit, error toasts, deep-link progress safety)
assert.ok(nbJs.includes("it.tags_list = it.tags"), "openInlineEdit must recompute it.tags_list");
assert.ok(nbJs.includes('$("#nb-imp-file")?.addEventListener("change"'), "import modal must reset preview when file changes");
assert.ok(nbJs.includes("hlReqSeq") && nbJs.includes("vocabReqSeq") && nbJs.includes("reviewReqSeq"), "notebook.js must guard async races");
assert.ok(nbJs.includes("submittingReview"), "submitReview must guard double-submits");
assert.ok(!nbJs.includes('toast(err.message, "err")'), "notebook.js must use toast(..., 'error'), not 'err'");
assert.ok(nbJs.includes("state=${st}"), "vocab export must pass state filter");
assert.ok(nbJs.includes('if (box && activeTab === "club") box.hidden = true;'), "Book Club tab must hide personal tag chips");
assert.ok(nbJs.includes("wrapCanvasText"), "quote card must use wrapCanvasText with CJK fallback");
assert.ok(nbJs.includes('(v.repetitions || 0) > 0 ? "review" : "new"'), "unsuspending never-reviewed vocab must restore to 'new'");
assert.ok(readerJs.includes("suppressProgressSave"), "reader.js must not clobber progress on ?cfi= deep link");
assert.ok(!readerJs.includes("if (!deepLinkInFlight) suppressProgressSave = false"), "relocate must not clear suppressProgressSave early");
assert.ok(readerJs.includes("pdfParsed.index >= 0 && pdfParsed.index < totalPages"), "PDF deep-link must check pdfParsed.index");
assert.ok(!readerJs.includes("pdfParsed.page"), "reader.js must not read nonexistent pdfParsed.page");
assert.ok(readerJs.includes("Promise.resolve(view.resolveNavigation(targetCfi))"), "EPUB deep-link must handle synchronous resolveNavigation");
assert.ok(!readerJs.includes("resolveNavigation?.(targetCfi)?.catch"), "must not optional-chain .catch on sync resolveNavigation");
assert.ok(readerJs.includes("defineGen"), "reader.js #sel-define must guard async races");
assert.ok(appJs.includes('if (currentView !== "home" && currentView !== "notebook") notebook.refreshDueBadge();'), "app.js must deduplicate initial review fetch");

// 7. Direct behavioral test of parsePdfCfi return shape
const parsedPdf = parsePdfCfi("pdf:p3:o10:20");
assert.deepEqual(parsedPdf, { index: 3, start: 10, end: 20 });
assert.equal(parsedPdf.page, undefined);
assert.equal(parsePdfCfi("epubcfi(/6/2)"), null);

console.log("test_notebook_ui.mjs: PASS");
