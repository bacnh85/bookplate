import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import {
  parsePdfCfi,
  pdfHighlightClass,
  buildPdfSearchRegex,
  wrapPdfTextSpan,
} from "../web/js/utils.js";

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

// 5. PDF text search and highlight hooks + JS unit execution tests
const pdfJs = read("web/foliate-js/pdf.js");
const fxlJs = read("web/foliate-js/fixed-layout.js");
const viewJs = read("web/foliate-js/view.js");
for (const needle of [
  "pdf-text-rendered",
  "book.getPageText",
  "container.replaceChildren()",
  "div.replaceChildren()",
  "renderTask?.cancel",
  ".bp-pdf-hl",
  ".bp-pdf-search",
]) {
  assert.ok(pdfJs.includes(needle), `web/foliate-js/pdf.js missing ${needle}`);
}
for (const needle of [
  "if (src && index != null && index >= 0) iframe.dataset.sectionIndex",
  "Number(frame.dataset.sectionIndex) >= 0",
]) {
  assert.ok(fxlJs.includes(needle), `web/foliate-js/fixed-layout.js missing ${needle}`);
}
assert.ok(viewJs.includes("./pdf.js?v="), "view.js must cache-bust pdf.js");
assert.ok(viewJs.includes("./fixed-layout.js?v="), "view.js must cache-bust fixed-layout.js");
for (const needle of [
  "parsePdfCfi",
  "getPdfTextOffset",
  "renderPdfHighlights",
  "getPageText",
  "ANNO_HIDDEN = () => view?.isFixedLayout && !IS_PDF()",
  '!ANNO_HIDDEN()',
]) {
  assert.ok(readerJs.includes(needle), `web/reader.js missing PDF support: ${needle}`);
}

// Unit-test pure PDF CFI, class-whitelist, and search regex helpers
assert.deepEqual(parsePdfCfi("pdf:p3:o10:25"), { index: 3, start: 10, end: 25 });
assert.equal(parsePdfCfi("pdf:p0:o5:5"), null);
assert.equal(parsePdfCfi("pdf:p0:o9:3"), null);
assert.equal(parsePdfCfi("epubcfi(/6/2!/4/2)"), null);

assert.equal(pdfHighlightClass("blue", "highlight"), "bp-pdf-hl bp-pdf-hl-blue");
assert.equal(pdfHighlightClass("evil\" onclick=\"alert(1)", "highlight"), "bp-pdf-hl bp-pdf-hl-yellow");
assert.equal(pdfHighlightClass("yellow", "underline"), "bp-pdf-hl bp-pdf-hl-under");

const reMulti = buildPdfSearchRegex("a b");
assert.ok(reMulti.test("alpha a   b beta"));
reMulti.lastIndex = 0;
assert.equal(reMulti.test("ab"), false, "multi-word query 'a b' must not match 'ab'");

// Mock DOM execution test for wrapPdfTextSpan across multi-span textLayer + .endOfContent exclusion + overlap
class MockText {
  constructor(val) { this.nodeType = 3; this.nodeValue = val; this.parentNode = null; }
  splitText(offset) {
    const rest = new MockText(this.nodeValue.slice(offset));
    this.nodeValue = this.nodeValue.slice(0, offset);
    this.parentNode.insertAfter(rest, this);
    return rest;
  }
}
class MockEl {
  constructor(tag, cls = "") {
    this.nodeType = 1;
    this.tagName = tag;
    this.className = cls;
    this.childNodes = [];
    this.parentNode = null;
  }
  get parentElement() { return this.parentNode; }
  closest(sel) {
    const name = sel.startsWith(".") ? sel.slice(1) : sel;
    let cur = this;
    while (cur) {
      if (cur.className?.split(/\s+/).includes(name)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  append(...kids) {
    for (const k of kids) { k.parentNode = this; this.childNodes.push(k); }
  }
  appendChild(k) { this.append(k); return k; }
  insertAfter(newNode, refNode) {
    const i = this.childNodes.indexOf(refNode);
    newNode.parentNode = this;
    this.childNodes.splice(i + 1, 0, newNode);
  }
  replaceChild(newNode, oldNode) {
    const i = this.childNodes.indexOf(oldNode);
    oldNode.parentNode = null;
    newNode.parentNode = this;
    this.childNodes.splice(i, 1, newNode);
  }
  text() { return this.childNodes.map((c) => (c.nodeType === 3 ? c.nodeValue : c.text())).join(""); }
}
const mockDoc = {
  createTreeWalker(root) {
    const flat = [];
    (function walk(n) {
      for (const c of n.childNodes) {
        if (c.nodeType === 3) flat.push(c);
        else walk(c);
      }
    })(root);
    let idx = 0;
    return { nextNode: () => (idx < flat.length ? flat[idx++] : null) };
  },
};
const textLayer = new MockEl("div", "textLayer");
textLayer.ownerDocument = mockDoc;
const s1 = new MockEl("span"); s1.append(new MockText("Hello "));
const s2 = new MockEl("span"); s2.append(new MockText("world!"));
const eoc = new MockEl("div", "endOfContent"); eoc.append(new MockText("IGNORED"));
textLayer.append(s1, s2, eoc);

wrapPdfTextSpan(textLayer, 3, 9, () => new MockEl("mark", "bp-pdf-hl"));
assert.equal(s1.childNodes.length, 2);
assert.equal(s1.childNodes[0].nodeValue, "Hel");
assert.equal(s1.childNodes[1].tagName, "mark");
assert.equal(s1.childNodes[1].text(), "lo ");
assert.equal(s2.childNodes[0].tagName, "mark");
assert.equal(s2.childNodes[0].text(), "wor");
assert.equal(s2.childNodes[1].nodeValue, "ld!");
assert.equal(eoc.childNodes[0].nodeValue, "IGNORED");
// Overlapping second span still sees identical character offsets 0..12
wrapPdfTextSpan(textLayer, 6, 11, () => new MockEl("mark", "bp-pdf-search"));
assert.equal(textLayer.text(), "Hello world!IGNORED");

console.log("test_reader_tools_ui.mjs: ok");
