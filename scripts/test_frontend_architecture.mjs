/* Frontend architecture guardrail tests — mechanical invariants across web/app.js, web/reader.js, and web/js/*.js. */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

function stripComments(src) {
  return src.replace(
    /"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`|\/\*[\s\S]*?\*\/|\/\/[^\n]*/g,
    (tok) => (tok.startsWith("/*") || tok.startsWith("//") ? " " : tok),
  );
}

const webJsFiles = fs.readdirSync(path.join(ROOT, "web/js"))
  .filter((f) => f.endsWith(".js"))
  .sort()
  .map((f) => `web/js/${f}`);
const allFrontendFiles = ["web/app.js", "web/reader.js", ...webJsFiles];

// 1. Zero native alert(), prompt(), confirm() calls in frontend JS
for (const rel of allFrontendFiles) {
  const code = stripComments(read(rel));
  assert.ok(
    !/\b(alert|prompt|confirm)\s*\(/.test(code),
    `${rel} must not call native alert/prompt/confirm`,
  );
}

// 2. Single "bookplate-api-v1" cache-name owner across app/reader/helpers
const cacheOwner = "web/js/offline_book_cache.js";
assert.ok(
  stripComments(read(cacheOwner)).includes('"bookplate-api-v1"'),
  `${cacheOwner} must own the "bookplate-api-v1" cache name`,
);
for (const rel of allFrontendFiles) {
  if (rel === cacheOwner) continue;
  const code = stripComments(read(rel));
  assert.ok(
    !code.includes('"bookplate-api-v1"') && !code.includes("'bookplate-api-v1'"),
    `${rel} must use offline_book_cache.js instead of hardcoding "bookplate-api-v1"`,
  );
}

// 3. Zero raw fetch() calls outside transport/offline-cache adapters
const fetchOwners = new Set([
  "web/js/client_transport.js",
  "web/js/offline_book_cache.js",
]);
for (const rel of allFrontendFiles) {
  if (fetchOwners.has(rel)) continue;
  const code = stripComments(read(rel));
  assert.ok(
    !/(?<![.\w$])fetch\s*\(/.test(code),
    `${rel} must route HTTP calls through ClientTransport instead of calling fetch()`,
  );
}

// 4. Zero unguarded localStorage.getItem / setItem calls outside web/js/utils.js
for (const rel of allFrontendFiles) {
  if (rel === "web/js/utils.js") continue;
  const unguarded = stripComments(read(rel)).replace(/try\s*\{[^}]*localStorage[^}]*\}\s*catch/g, "");
  assert.ok(
    !/[^.\w]localStorage\.(get|set)Item/.test(unguarded),
    `${rel} must guard localStorage.getItem/setItem or use lsGet/lsSet from web/js/utils.js`,
  );
}

// 5. Internal imports under web/js/*.js must be relative and directly loadable in Node 22+
for (const rel of webJsFiles) {
  const code = stripComments(read(rel));
  assert.ok(
    !/\bfrom\s+["']\/js\//.test(code) && !/\bimport\s*\(\s*["']\/js\//.test(code),
    `${rel} must use relative "./..." imports instead of root-relative "/js/..."`,
  );
  await import(pathToFileURL(path.join(ROOT, rel)).href);
}

// 6. web/reader.js must derive stamped Literata font URLs from reader.html <style> rules
const readerCode = stripComments(read("web/reader.js"));
assert.ok(
  readerCode.includes("function literataFontRules()") && readerCode.includes("document.head?.querySelectorAll"),
  "web/reader.js must derive Literata @font-face URLs from reader.html <style> tags so ?v= stamps match sw.js SHELL",
);

console.log("frontend architecture checks passed");
