import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

const indexHtml = read("web/index.html");
const appJs = read("web/app.js");
const appCss = read("web/app.css");

// 1. All new DOM IDs must exist in web/index.html
const requiredIds = [
  "side-smart-shelves",
  "nav-new-smart-shelf",
  "library-view-actions",
  "smart-shelf-actions",
  "smart-shelf-edit",
  "smart-shelf-delete",
  "author-actions",
  "author-back-btn",
  "author-store-btn",
  "author-groups",
  "author-hub",
  "smart-shelf-dialog",
  "ss-close",
  "ss-title",
  "ss-presets",
  "ss-form",
  "ss-name",
  "ss-match",
  "ss-sort",
  "ss-add-rule",
  "ss-rules",
  "ss-preview-count",
  "ss-preview-list",
  "ss-error",
  "ss-delete",
  "ss-save",
  "nav-series",
  "nav-authors",
  "tag-chips",
  "search-scope-bar",
  "search-entire-btn",
  "bulk-col-remove",
  "bulk-tag-add",
  "bulk-tag-remove",
  "bulk-remeta",
  "bulk-group",
];

for (const id of requiredIds) {
  assert.ok(indexHtml.includes(`id="${id}"`), `web/index.html missing #${id}`);
}

// 2. No inline handlers or native dialog calls
assert.ok(!/\son[a-z]+\s*=/i.test(indexHtml), "index.html must not contain inline event handlers");
assert.ok(!/\b(alert|prompt|confirm)\s*\(/.test(appJs), "app.js must not call native alert/prompt/confirm");

// 3. API & routing wiring in web/app.js
for (const needle of [
  "/api/smart-shelves",
  "/api/smart-shelves/preview",
  "/api/authors",
  "#smart-shelf/",
  "#authors",
  "#author/",
  "openAuthorHub",
  "loadSmartShelves",
  "openSmartShelfDialog",
  '["authors", "Authors"]',
  "/api/tags",
  "loadPersonalTags",
  "smartShelfSortOverride",
  "ss-format-picker",
  "ss-preview-item",
  "collection_remove",
  "tag_add",
  "tag_remove",
  '"remetadata"',
  '"group"',
  "has_highlights",
  "in_collection",
  "reread_count",
  "started_at",
  "finished_at",
  "ownership",
  "not_contains",
]) {
  assert.ok(appJs.includes(needle), `web/app.js missing expected wiring: ${needle}`);
}

// 4. CSS tokens & classes present
for (const cls of ["#smart-shelf-dialog", ".author-grid", ".author-card", ".author-link"]) {
  assert.ok(appCss.includes(cls), `web/app.css missing style for ${cls}`);
}

console.log("smart shelves & author hub UI checks passed");
