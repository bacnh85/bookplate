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
  "bc-results",
]) {
  assert.ok(indexHtml.includes(`id="${id}"`), `web/index.html missing #${id}`);
}

assert.ok(!/\b(alert|prompt|confirm)\s*\(/.test(appJs), "app.js must not call native alert/prompt/confirm");
assert.ok(appJs.includes("/api/me/email"), "app.js wires self-service email update");
assert.ok(appJs.includes("/email`") && appJs.includes("/api/admin/users/"), "app.js wires admin user email update");
assert.ok(appJs.includes("/broadcast/preview?target="), "app.js wires broadcast preview");
assert.ok(appJs.includes("/broadcast`") && appJs.includes("/api/admin/broadcasts"), "app.js wires broadcast start & reports");
assert.ok(appJs.includes("Email to all users…"), "book menu includes admin broadcast action");
assert.ok(appCss.includes("#broadcast-dialog"), "app.css styles broadcast dialog");
assert.ok(docsHtml.includes("/api/me/email") && docsHtml.includes("/api/admin/books/{id}/broadcast"), "docs.html documents broadcast & email APIs");

console.log("broadcast UI checks passed");
