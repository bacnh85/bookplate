import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

const readerHtml = read("web/reader.html");
const readerJs = read("web/reader.js");
const indexHtml = read("web/index.html");
const appJs = read("web/app.js");
const swJs = read("web/sw.js");

// 1. Reader HTML IDs
for (const id of [
  "sel-translate",
  "sel-quote",
  "translate-pop",
  "translate-lang",
  "translate-body",
  "translate-retry",
  "translate-close",
  "quote-pop",
  "quote-preview",
  "quote-copy",
  "quote-download",
  "quote-close",
  "tts-neural-wrap",
  "tts-neural",
  "tts-neural-voice-wrap",
  "tts-neural-voice",
  "cbz-rtl-wrap",
  "cbz-rtl",
  "anno-export-obsidian",
  "profile-status",
]) {
  assert.ok(readerHtml.includes(`id="${id}"`), `web/reader.html missing #${id}`);
}
assert.ok(/\/reader\.js\?v=(2[6-9]|[3-9]\d)/.test(readerHtml), "web/reader.html must reference /reader.js?v>=26");

// 2. Reader JS wiring
for (const needle of [
  "/api/translate",
  "reader-translate-lang",
  "renderQuoteCard",
  "/api/tts/config",
  "/api/tts",
  "reader-tts-neural",
  "reader-tts-neural-voice",
  "reader-profile-",
  "reader-cbz-rtl",
  "/api/fonts",
  "format=obsidian",
]) {
  assert.ok(readerJs.includes(needle), `web/reader.js missing wiring: ${needle}`);
}

// 3. Index HTML & app.js wiring
for (const id of [
  "set-tts-enabled",
  "set-tts-key",
  "set-tts-base",
  "set-tts-model",
  "set-tts-voice",
  "admin-font-file",
  "admin-font-upload-btn",
  "admin-fonts-list",
  "sd-export-obsidian",
]) {
  assert.ok(indexHtml.includes(`id="${id}"`), `web/index.html missing #${id}`);
}
assert.ok(indexHtml.includes('data-clear="tts.api_key"'), 'web/index.html missing data-clear="tts.api_key"');
assert.ok(/\/app\.css\?v=(2[2-9]|[3-9]\d)/.test(indexHtml), "web/index.html must reference /app.css?v>=22");
assert.ok(/\/app\.js\?v=(4[2-9]|[5-9]\d)/.test(indexHtml), "web/index.html must reference /app.js?v>=42");

for (const needle of [
  '"tts.api_key"',
  '"tts.enabled"',
  '"tts.base_url"',
  '"tts.model"',
  '"tts.voice"',
  "/api/fonts",
  "/api/admin/fonts",
  "format=obsidian",
]) {
  assert.ok(appJs.includes(needle), `web/app.js missing wiring: ${needle}`);
}

// 4. Service worker excludes new uncacheable endpoints
for (const needle of ["translate", "tts", "export\\.(?:md|json)"]) {
  assert.ok(swJs.includes(needle), `web/sw.js missing API cache exclusion: ${needle}`);
}

console.log("test_reader_tools_ui.mjs: ok");
