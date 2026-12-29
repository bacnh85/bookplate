import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

const indexHtml = read("web/index.html");
const appJs = read("web/app.js");
const appCss = read("web/app.css");
const docsHtml = read("web/docs.html");

for (const id of [
  "auth-email",
  "email-form",
  "account-email",
  "nu-email",
  "admin-broadcast-list",
  "sd-broadcast",
  "broadcast-dialog",
  "bc-close",
  "bc-book-info",
  "bc-target",
  "bc-scope",
  "bc-users-wrap",
  "bc-users-list",
  "bc-notice",
  "bc-preview-summary",
  "bc-preview-details",
  "bc-preview-list",
  "bc-form",
  "bc-subject",
  "bc-message",
  "bc-send",
  "bc-error",
  "bc-progress",
  "bc-status-line",
  "bc-bar-fill",
  "bc-retry-btn",
  "bc-results",
  "account-kindle-opt-out",
  "logout-all-revoke-tokens",
  "token-expires-days",
  "set-ingest-user",
  "ingest-scan-btn",
  "ingest-failed-list",
  "admin-diagnostics",
  "admin-gc-files",
  "audit-search",
  "audit-action-filter",
]) {
  assert.ok(indexHtml.includes(`id="${id}"`), `web/index.html missing #${id}`);
}

assert.ok(!/\b(alert|prompt|confirm)\s*\(/.test(appJs), "app.js must not call native alert/prompt/confirm");
assert.ok(appJs.includes("/api/me/email"), "app.js wires self-service email update");
assert.ok(appJs.includes("/api/me/broadcast-preferences"), "app.js wires Kindle broadcast opt-out");
assert.ok(appJs.includes("/email`") && appJs.includes("/api/admin/users/"), "app.js wires admin user email update");
assert.ok(appJs.includes("/broadcast/preview?"), "app.js wires broadcast preview");
assert.ok(appJs.includes("/broadcast`") && appJs.includes("/api/admin/broadcasts"), "app.js wires broadcast start & reports");
assert.ok(appJs.includes("/retry`"), "app.js wires broadcast retry failed");
assert.ok(appJs.includes("Broadcast…"), "book menu includes unified Broadcast action");
assert.ok(appCss.includes("#broadcast-dialog"), "app.css styles broadcast dialog");
assert.ok(docsHtml.includes("/api/me/email") && docsHtml.includes("/api/admin/books/{id}/broadcast"), "docs.html documents broadcast & email APIs");

console.log("broadcast UI checks passed");
