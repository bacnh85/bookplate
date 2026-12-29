import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

const indexHtml = read("web/index.html");
const appJs = read("web/app.js");
const appCss = read("web/app.css");

for (const id of [
  "sd-match-meta",
  "sd-lock-cover",
  "meta-match-dialog",
  "mm-close",
  "mm-search-form",
  "mm-query",
  "mm-isbn",
  "mm-search",
  "mm-status",
  "mm-results",
  "mm-fields-wrap",
  "mm-fields",
  "mm-lock",
  "mm-apply",
  "set-hardcover-key",
  "sd-autolock",
  "sd-tag-links",
  "sd-tags-datalist",
  "sd-tags-suggestions",
]) {
  assert.ok(indexHtml.includes(`id="${id}"`), `web/index.html missing #${id}`);
}

for (const field of [
  "title",
  "authors",
  "series",
  "series_index",
  "categories",
  "year",
  "language",
  "isbn",
  "description",
  "cover",
]) {
  assert.ok(
    indexHtml.includes(`data-lock-field="${field}"`),
    `web/index.html missing lock toggle for ${field}`,
  );
}

assert.ok(indexHtml.includes('data-clear="hardcover.api_key"'), "web/index.html missing hardcover clear button");
assert.ok(!/\son[a-z]+\s*=/i.test(indexHtml), "index.html must not contain inline event handlers");
assert.ok(!/\b(alert|prompt|confirm)\s*\(/.test(appJs), "app.js must not call native alert/prompt/confirm");
assert.ok(!/\bonerror\s*=\s*["']/i.test(appJs), "app.js must not inject inline onerror");

for (const needle of [
  "/metadata/candidates",
  "/metadata/apply",
  "/locks",
  "embed_meta=1",
  "Download (updated metadata)",
  "hardcover.api_key",
  "#set-hardcover-key",
  "#meta-match-dialog",
  "safeHttpUrl(cand.cover_url)",
  'img.referrerPolicy = "no-referrer"',
  "Kindle accepts only EPUB, PDF, and FB2",
  'params.set("isbn", isbn)',
  "mm-cur-val",
  "mm-cand-val",
  "sd-autolock",
  "meta-filter-link",
  "Personal tags:",
]) {
  assert.ok(appJs.includes(needle), `web/app.js missing wiring: ${needle}`);
}

for (const cls of ["#meta-match-dialog", ".mm-card", ".mm-fields-wrap", ".lock-btn.locked"]) {
  assert.ok(appCss.includes(cls), `web/app.css missing style for ${cls}`);
}

console.log("metadata tools UI checks passed");
