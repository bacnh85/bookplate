import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

const indexHtml = read("web/index.html");
const appJs = read("web/app.js");
const appCss = read("web/app.css");
const docsHtml = read("web/docs.html");
const swJs = read("web/sw.js");

// 1. All new Kobo DOM IDs must exist in web/index.html
const requiredIds = [
  "kobo-sync-sec",
  "kobo-gen-btn",
  "kobo-revoke-btn",
  "kobo-token-shown",
  "kobo-enabled",
  "kobo-shelf-type",
  "kobo-shelf-id",
  "kobo-kepub",
  "kobo-save-btn",
  "kobo-status-line",
  "kobo-config-form",
];

for (const id of requiredIds) {
  assert.ok(indexHtml.includes(`id="${id}"`), `web/index.html missing #${id}`);
}

// 2. Kobo documentation tab and section
assert.ok(indexHtml.includes('data-doc="kobo"'), "web/index.html missing data-doc=\"kobo\" tab");
assert.ok(docsHtml.includes('<section data-doc="kobo"'), "web/docs.html missing <section data-doc=\"kobo\"");
assert.ok(docsHtml.includes("Kobo eReader.conf"), "web/docs.html missing Kobo eReader.conf instructions");
assert.ok(docsHtml.includes("api_endpoint="), "web/docs.html missing api_endpoint= instructions");

// 3. Service worker excludes /kobo/ and /api/kobo
assert.ok(swJs.includes('path.startsWith("/kobo/")'), "web/sw.js must bypass /kobo/ paths");
assert.ok(swJs.includes("|kobo|") || /api\\\/.*kobo/.test(swJs), "web/sw.js must include kobo in never-cached /api/ regex");

// 4. API & UI wiring in web/app.js
for (const needle of [
  '"kobo"',
  "loadKoboConfig",
  "/api/kobo/config",
  "/api/kobo/token",
  "#kobo-gen-btn",
  "#kobo-revoke-btn",
  "#kobo-token-shown",
  "#kobo-config-form",
  "#kobo-shelf-type",
  "#kobo-shelf-id",
  "#kobo-kepub",
  "#kobo-enabled",
]) {
  assert.ok(appJs.includes(needle), `web/app.js missing expected Kobo wiring: ${needle}`);
}

// 5. Hygiene checks
assert.ok(!/\son[a-z]+\s*=/i.test(indexHtml), "index.html must not contain inline event handlers");
assert.ok(!/\b(alert|prompt|confirm)\s*\(/.test(appJs), "app.js must not call native alert/prompt/confirm");
assert.ok(appCss.includes(".kobo-card"), "web/app.css missing .kobo-card styling");

console.log("kobo UI checks passed");
