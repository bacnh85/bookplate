import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

const indexHtml = read("web/index.html");
const appJs = read("web/app.js");
const appCss = read("web/app.css");

// 1. All new Feature 4 DOM IDs must exist in web/index.html
const requiredIds = [
  // Journal in #shelf-detail-dialog
  "sd-stars",
  "sd-journal-sec",
  "sd-journal-form",
  "sd-started-at",
  "sd-finished-at",
  "sd-tags",
  "sd-review",
  "sd-journal-save",
  "sd-reread-count",
  "sd-reread-add",
  "sd-reread-form",
  "sd-reread-save",
  "sd-rereads-list",
  // Formats / editions grouping in #shelf-detail-dialog & Library toolbar
  "sd-formats-sec",
  "sd-formats-list",
  "sd-group-btn",
  "sd-ungroup-btn",
  "sd-group-picker",
  "sd-group-search",
  "sd-group-results",
  "sd-group-confirm",
  "group-editions-btn",
  // Wishlist sidebar & view
  "nav-wishlist",
  "wishlist-view",
  "wl-form",
  "wl-title",
  "wl-authors",
  "wl-isbn",
  "wl-notes",
  "wishlist-list",
  "wishlist-empty",
  // Import & Sync settings tab
  "admin-import",
  "import-gr-form",
  "import-gr-file",
  "import-gr-wishlist",
  "import-gr-result",
  "import-calibre-form",
  "import-calibre-file",
  "import-calibre-wishlist",
  "import-calibre-result",
  "hc-scrobble-form",
  "hc-token",
  "hc-enabled",
  "hc-status",
  "hc-clear",
  "hc-test-btn",
  "hc-test-result",
  "hardcover-admin-test-btn",
  "hardcover-admin-test-result",
];

for (const id of requiredIds) {
  assert.ok(indexHtml.includes(`id="${id}"`), `web/index.html missing #${id}`);
}

assert.ok(indexHtml.includes('data-tab="import"'), 'web/index.html missing data-tab="import"');

// 2. API & UI wiring in web/app.js
for (const needle of [
  "shelfGroupEditions",
  "group_editions=1",
  "alt_formats",
  "/reads",
  "/group",
  "/api/wishlist",
  "/api/import/goodreads",
  "/api/import/calibre",
  "/api/integrations/hardcover",
  "/api/integrations/hardcover/test",
  "/api/admin/hardcover/test",
  "last_error",
  "loadWishlist",
  "loadHardcoverConfig",
  '"import"',
  '"wishlist"',
  "star-slot",
  "Find in Store",
  "matchesFormatFilter",
  "Link as edition",
  "Dismiss",
  "Update entry",
  "PATCH",
  "splitAuthorsPreserveLastFirst",
  "renderGroupPickerResults",
]) {
  assert.ok(appJs.includes(needle), `web/app.js missing expected Feature 4 wiring: ${needle}`);
}

// 3. CSS classes
for (const cls of [".star-slot", ".tile-formats", ".wl-card", ".import-card", ".sd-reread-row", ".sd-group-choice", ".transfer-actions"]) {
  assert.ok(appCss.includes(cls), `web/app.css missing ${cls}`);
}

// 4. Hygiene checks
assert.ok(!/\son[a-z]+\s*=/i.test(indexHtml), "index.html must not contain inline event handlers");
assert.ok(!/\b(alert|prompt|confirm)\s*\(/.test(appJs), "app.js must not call native alert/prompt/confirm");

console.log("journal + import + wishlist + formats UI checks passed");
