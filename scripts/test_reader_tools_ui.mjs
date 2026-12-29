import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import {
  parsePdfCfi,
  pdfHighlightClass,
  buildPdfSearchRegex,
  wrapPdfTextSpan,
} from "../web/js/reader_format.js";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

const readerHtml = read("web/reader.html");
const readerJs = read("web/reader.js");
const indexHtml = read("web/index.html");
const appJs = read("web/app.js");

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

// 2b. Offline reading outbox + shelf offline badge & filter wiring
assert.ok(readerHtml.includes('id="offline-sync-status"'), "web/reader.html missing #offline-sync-status");
for (const needle of [
  "createOfflineOutbox",
  "Saved offline — will sync",
  "applyPendingAnnotations",
  "drainOutboxAndRefresh",
  'addEventListener("online"',
]) {
  assert.ok(readerJs.includes(needle), `web/reader.js missing offline outbox wiring: ${needle}`);
}
for (const needle of [
  "createOfflineOutbox",
  "tile-offline",
  '["offline", "Offline"]',
  'metaFilter === "offline"',
  'addEventListener("online"',
]) {
  assert.ok(appJs.includes(needle), `web/app.js missing offline UI/outbox wiring: ${needle}`);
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

// 4. PDF text search and highlight hooks + JS unit execution tests
const pdfJs = read("web/foliate-js/pdf.js");
const fxlJs = read("web/foliate-js/fixed-layout.js");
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

// 5. Reflowable TTS (web/foliate-js/tts.js) behavioral tests + view.js scrollToAnchor wrapping
{
  const ttsSrc = read("web/foliate-js/tts.js");
  assert.ok(
    ttsSrc.includes('mark[name="${CSS.escape(mark)}"]'),
    "web/foliate-js/tts.js #getMarkElement missing closing bracket in attribute selector",
  );

  // Stub minimal DOM globals needed to instantiate and exercise TTS in Node
  const origXMLSerializer = globalThis.XMLSerializer;
  const origCSS = globalThis.CSS;
  const origRange = globalThis.Range;
  const origDocument = globalThis.document;
  const origNodeFilter = globalThis.NodeFilter;
  try {
    globalThis.XMLSerializer = class {
      serializeToString(d) { return d.__text || ""; }
    };
    globalThis.CSS = { escape: (s) => String(s) };
    globalThis.Range = { END_TO_START: 3, START_TO_START: 0 };
    globalThis.NodeFilter = { SHOW_TEXT: 4, SHOW_ELEMENT: 1, FILTER_ACCEPT: 1, FILTER_REJECT: 2, FILTER_SKIP: 3 };
    const makeMockRange = (id = 0, text = "") => ({
      id,
      text,
      commonAncestorContainer: { tagName: "P", lang: "en", parentElement: null, getAttributeNS: () => null },
      startContainer: { tagName: "P", parentElement: null, getAttributeNS: () => null },
      endContainer: { tagName: "P", parentElement: null, getAttributeNS: () => null },
      collapsed: false,
      setStart(n) {
        this.id = n.__range?.id ?? this.id;
        this.text = n.__range?.text ?? this.text;
        this.commonAncestorContainer = n;
        this.startContainer = n;
      },
      setEndBefore() {},
      setEndAfter() {},
      insertNode() {},
      cloneRange() { return makeMockRange(this.id, this.text); },
      compareBoundaryPoints(_how, other) { return this.id - other.id; },
      intersectsNode() { return true; },
      getClientRects() { return []; },
      toString() { return this.text; },
      cloneContents() {
        return {
          textContent: this.text,
          childNodes: [],
          nodeType: 11,
          nodeName: "#document-fragment",
        };
      },
    });
    const fakeBlocks = [
      makeMockRange(0, "First sentence."),
      makeMockRange(1, "Second sentence."),
      makeMockRange(2, "Third sentence."),
    ];
    let queriedSelector = "";
    const fakeNodes = fakeBlocks.map((r) => ({
      nodeType: 1,
      tagName: "P",
      localName: "p",
      lang: "en",
      textContent: r.text,
      __range: r,
      parentElement: null,
      childNodes: [],
      getAttributeNS: () => null,
    }));
    const fakeDocWithSelect = {
      body: {
        lang: "en",
        getAttributeNS: () => null,
        tagName: "BODY",
        parentElement: null,
        childNodes: fakeNodes,
        firstChild: fakeNodes[0],
        lastChild: fakeNodes[fakeNodes.length - 1],
      },
      createRange: () => makeMockRange(0, ""),
      createTreeWalker() {
        let i = 0;
        return {
          nextNode: () => {
            if (i < fakeNodes.length) {
              const n = fakeNodes[i++];
              this.currentNode = n;
              return n;
            }
            return null;
          },
          firstChild: () => null,
          nextSibling: () => null,
          parentNode: () => null,
          currentNode: null,
        };
      },
      querySelector(sel) { queriedSelector = sel; return null; },
    };
    const fakeMarkEl = {
      dataset: {},
      setAttribute() {},
      setAttributeNS() {},
      append() {},
    };
    globalThis.document = {
      createElement: () => ({ ...fakeMarkEl, dataset: {} }),
      implementation: {
        createDocument: () => ({
          documentElement: {
            replaceWith() {},
            setAttribute() {},
            setAttributeNS() {},
            append() {},
          },
          createElementNS: () => ({ ...fakeMarkEl }),
          importNode: () => ({}),
          querySelector(sel) { queriedSelector = sel; return null; },
          __text: "<speak>ok</speak>",
        }),
      },
      createRange: () => makeMockRange(0, ""),
    };

    const { TTS } = await import("../web/foliate-js/tts.js");
    const highlighted = [];
    const fakeWalker = function* (range, makeSeg) {
      const text = range.text ?? range.textContent ?? "";
      yield* makeSeg([text], () => range.cloneRange?.() ?? makeMockRange(0, text));
    };
    const tts = new TTS(
      fakeDocWithSelect,
      fakeWalker,
      (r) => highlighted.push(r.id),
      "sentence",
    );
    const s0 = tts.start();
    assert.ok(s0, "tts.start() should return SSML");
    assert.deepEqual(highlighted, [0], "tts.start() must invoke highlight on first block");
    assert.equal(tts.currentRange?.id, 0);

    // next(false) during active playback must highlight
    const s1 = tts.next(false);
    assert.ok(s1);
    assert.deepEqual(highlighted, [0, 1], "tts.next(false) must invoke highlight during active playback");
    assert.equal(tts.currentRange?.id, 1);

    // next(false, false) for lookahead prefetch must NOT move highlight prematurely
    const s2 = tts.next(false, false);
    assert.ok(s2);
    assert.deepEqual(highlighted, [0, 1], "tts.next(false, false) must NOT highlight prefetched item");
    assert.equal(tts.currentRange?.id, 2);

    // from(range) starts at the matching block and highlights it
    highlighted.length = 0;
    const sf = tts.from(makeMockRange(1, "Second sentence."));
    assert.ok(sf);
    assert.deepEqual(highlighted, [1], "tts.from(range) must highlight starting block/mark");
    assert.equal(queriedSelector, 'mark[name="0"]', "from() must query mark with valid CSS attribute selector");

    // from(outOfRange) must return undefined cleanly instead of throwing
    assert.equal(tts.from(makeMockRange(99, "Past end")), undefined);
    assert.equal(tts.currentRange, null);
  } finally {
    globalThis.XMLSerializer = origXMLSerializer;
    globalThis.CSS = origCSS;
    globalThis.Range = origRange;
    globalThis.document = origDocument;
    globalThis.NodeFilter = origNodeFilter;
  }

  // view.js must always call scrollToAnchor(range, true) even when custom highlight is passed
  const viewJs = read("web/foliate-js/view.js");
  assert.ok(
    viewJs.includes("scrollToAnchor(range, true)") && viewJs.includes("const onHighlight ="),
    "web/foliate-js/view.js initTTS must wrap custom highlight with scrollToAnchor(range, true)",
  );
}

// 6. FixedLayout scrolled flow for PDFs
{
  assert.ok(
    fxlJs.includes("'flow'") && fxlJs.includes("case 'flow':"),
    "web/foliate-js/fixed-layout.js must observe and handle flow attribute",
  );
  assert.ok(
    fxlJs.includes("scrolled"),
    "web/foliate-js/fixed-layout.js must implement scrolled flow mode",
  );
}

// 7. Ticket 05 reader.html & reader.js wiring checks
{
  assert.ok(readerHtml.includes('id="translate-vocab-word"'), "reader.html missing #translate-vocab-word editable input");
  assert.ok(readerHtml.includes('class="reflow-only"'), "reader.html missing .reflow-only markers for PDF type-panel");
  assert.ok(readerJs.includes("supportsBookmarks"), "reader.js missing CBZ supportsBookmarks handling");
  assert.ok(readerJs.includes("parseCbzPageIndex"), "reader.js missing parseCbzPageIndex import/usage");
  assert.ok(readerJs.includes("getPageText"), "reader.js missing PDF TTS getPageText integration");
  assert.ok(readerJs.includes("NEURAL_LOOKAHEAD"), "reader.js missing Neural TTS lookahead prefetch");
  assert.ok(readerJs.includes("tts.from("), "reader.js missing tts.from(view.lastLocation.range)");
  assert.ok(readerJs.includes("translate-vocab-word"), "reader.js missing #translate-vocab-word wiring");
  assert.ok(readerJs.includes("\\p{L}"), "reader.js #sel-define must use Unicode-aware letter matching");
  assert.ok(!readerJs.includes("if (!lastDefine || !lastDefine.definition) return;"),
    "reader.js #dict-save-vocab must allow saving without a dictionary definition");
}

console.log("test_reader_tools_ui.mjs: ok");
