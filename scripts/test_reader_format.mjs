import assert from "node:assert/strict";
import {
  parsePdfCfi,
  parseCbzPageIndex,
  pdfHighlightClass,
  buildPdfSearchRegex,
  getPdfTextOffset,
  wrapPdfTextSpan,
  createReaderFormat,
  createNoopFormat,
} from "../web/js/reader_format.js";

// Lightweight DOM stub for PDF textLayer tests
class MockText {
  constructor(val) {
    this.nodeType = 3;
    this.nodeValue = val;
    this.parentNode = null;
  }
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
    this.dataset = {};
    this.listeners = new Map();
    this.ownerDocument = null;
    this.title = "";
  }
  get parentElement() { return this.parentNode; }
  get textContent() { return this.text(); }
  text() {
    return this.childNodes.map((c) => (c.nodeType === 3 ? c.nodeValue : c.text())).join("");
  }
  closest(sel) {
    const name = sel.startsWith(".") ? sel.slice(1) : sel;
    let cur = this;
    while (cur) {
      if (cur.className?.split(/\s+/).includes(name)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  contains(node) {
    if (node === this) return true;
    for (const c of this.childNodes) {
      if (c === node) return true;
      if (c.nodeType === 1 && c.contains(node)) return true;
    }
    return false;
  }
  append(...kids) {
    for (const k of kids) {
      k.parentNode = this;
      if (this.ownerDocument && !k.ownerDocument) k.ownerDocument = this.ownerDocument;
      this.childNodes.push(k);
    }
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
  replaceWith(...nodes) {
    const parent = this.parentNode;
    if (!parent) return;
    const i = parent.childNodes.indexOf(this);
    if (i < 0) return;
    for (const n of nodes) n.parentNode = parent;
    parent.childNodes.splice(i, 1, ...nodes);
    this.parentNode = null;
  }
  normalize() {
    let i = 0;
    while (i < this.childNodes.length) {
      const cur = this.childNodes[i];
      if (cur.nodeType === 3) {
        while (i + 1 < this.childNodes.length && this.childNodes[i + 1].nodeType === 3) {
          cur.nodeValue += this.childNodes[i + 1].nodeValue;
          this.childNodes.splice(i + 1, 1);
        }
        if (cur.nodeValue === "") {
          this.childNodes.splice(i, 1);
          continue;
        }
      } else if (cur.nodeType === 1) {
        cur.normalize();
      }
      i++;
    }
  }
  matchesClass(cls) {
    return this.className.split(/\s+/).includes(cls);
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
  querySelectorAll(sel) {
    const selectors = sel.split(",").map((s) => s.trim());
    const matchOne = (el, s) => {
      const dotIdx = s.indexOf(".");
      if (dotIdx === 0) return el.matchesClass(s.slice(1));
      if (dotIdx > 0) {
        return el.tagName.toLowerCase() === s.slice(0, dotIdx).toLowerCase()
          && el.matchesClass(s.slice(dotIdx + 1));
      }
      return el.tagName.toLowerCase() === s.toLowerCase();
    };
    const out = [];
    const walk = (node) => {
      for (const c of node.childNodes) {
        if (c.nodeType === 1) {
          if (selectors.some((s) => matchOne(c, s))) out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
  addEventListener(type, fn) {
    const list = this.listeners.get(type) || [];
    list.push(fn);
    this.listeners.set(type, list);
  }
  dispatchEvent(type, ev = {}) {
    for (const fn of (this.listeners.get(type) || [])) fn(ev);
  }
}

function makeMockDoc(textLayer) {
  const doc = {
    body: new MockEl("body"),
    selection: { isCollapsed: true },
    listeners: new Map(),
    createElement(tag) {
      const el = new MockEl(tag);
      el.ownerDocument = doc;
      return el;
    },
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
    createRange() {
      let endNode = null, endOffset = 0;
      return {
        setStart() {},
        setEnd(n, o) { endNode = n; endOffset = o; },
        toString() {
          const flat = [];
          (function walk(n) {
            for (const c of n.childNodes) {
              if (c.nodeType === 3) flat.push(c);
              else walk(c);
            }
          })(textLayer);
          let out = "";
          for (const t of flat) {
            if (t === endNode) { out += t.nodeValue.slice(0, endOffset); break; }
            out += t.nodeValue;
          }
          return out;
        },
      };
    },
    querySelector(sel) { return sel === ".textLayer" ? textLayer : null; },
    getSelection() { return doc.selection; },
    addEventListener(type, fn) {
      const list = doc.listeners.get(type) || [];
      list.push(fn);
      doc.listeners.set(type, list);
    },
    dispatchEvent(type, ev = {}) {
      for (const fn of (doc.listeners.get(type) || [])) fn(ev);
    },
  };
  if (textLayer) textLayer.ownerDocument = doc;
  return doc;
}

// 1. Re-homed PDF helpers
assert.deepEqual(parsePdfCfi("pdf:p3:o10:25"), { index: 3, start: 10, end: 25 });
assert.equal(parsePdfCfi("pdf:p0:o5:5"), null);
assert.equal(parsePdfCfi("pdf:p0:o9:3"), null);
assert.equal(parsePdfCfi("epubcfi(/6/2!/4/2)"), null);

assert.equal(pdfHighlightClass("blue", "highlight"), "bp-pdf-hl bp-pdf-hl-blue");
assert.equal(pdfHighlightClass('evil" onclick="alert(1)', "highlight"), "bp-pdf-hl bp-pdf-hl-yellow");
assert.equal(pdfHighlightClass("yellow", "underline"), "bp-pdf-hl bp-pdf-hl-under");

const reMulti = buildPdfSearchRegex("a b");
assert.ok(reMulti.test("alpha a   b beta"));
reMulti.lastIndex = 0;
assert.equal(reMulti.test("ab"), false);
assert.equal(buildPdfSearchRegex("   "), null);

{
  const textLayer = new MockEl("div", "textLayer");
  const s1 = new MockEl("span"); const t1 = new MockText("Hello "); s1.append(t1);
  const s2 = new MockEl("span"); const t2 = new MockText("world!"); s2.append(t2);
  const eoc = new MockEl("div", "endOfContent"); eoc.append(new MockText("IGNORED"));
  textLayer.append(s1, s2, eoc);
  makeMockDoc(textLayer);

  const off = getPdfTextOffset(textLayer, { startContainer: t1, startOffset: 3, endContainer: t2, endOffset: 3 });
  assert.deepEqual(off, { start: 3, end: 9 });
  assert.equal(getPdfTextOffset(textLayer, { startContainer: new MockText("out"), startOffset: 0, endContainer: t2, endOffset: 1 }), null);

  wrapPdfTextSpan(textLayer, 3, 9, () => new MockEl("mark", "bp-pdf-hl"));
  assert.equal(s1.childNodes[0].nodeValue, "Hel");
  assert.equal(s1.childNodes[1].tagName, "mark");
  assert.equal(s1.childNodes[1].text(), "lo ");
  assert.equal(s2.childNodes[0].tagName, "mark");
  assert.equal(s2.childNodes[0].text(), "wor");
  assert.equal(eoc.childNodes[0].nodeValue, "IGNORED");
}

// 2. Capability flags per format
{
  const reflow = createReaderFormat({ ext: "epub", isFixedLayout: false, view: {} });
  assert.equal(reflow.kind, "reflow");
  assert.equal(reflow.isPdf, false);
  assert.equal(reflow.supportsAnnotations, true);
  assert.equal(reflow.supportsBookmarks, true);
  assert.equal(reflow.supportsSearch, true);

  const pdf = createReaderFormat({ ext: "pdf", isFixedLayout: true, view: {} });
  assert.equal(pdf.kind, "pdf");
  assert.equal(pdf.isPdf, true);
  assert.equal(pdf.supportsAnnotations, true);
  assert.equal(pdf.supportsBookmarks, true);
  assert.equal(pdf.supportsSearch, true);

  const cbz = createReaderFormat({ ext: "cbz", isFixedLayout: true, view: {} });
  assert.equal(cbz.kind, "fixed-image");
  assert.equal(cbz.isPdf, false);
  assert.equal(cbz.supportsAnnotations, false);
  assert.equal(cbz.supportsBookmarks, true);
  assert.equal(cbz.supportsSearch, false);
}

// 3. Reflow adapter behavior
{
  const added = [];
  const drawn = [];
  const went = [];
  const inits = [];
  let clearSearchCalls = 0;
  let iterReturnCalls = 0;

  const Overlayer = { highlight: "HL", underline: "UL" };
  const sampleAnnos = [
    { id: 1, cfi: "epubcfi(/6/2!/4/2)", color: "green", note: "my note", kind: "highlight" },
    { id: 2, cfi: "epubcfi(/6/2!/4/4)", color: "under", note: "", kind: "underline" },
    { id: 3, cfi: "epubcfi(/6/2!/4/6)", color: "yellow", note: "", kind: "bookmark" },
  ];
  const byValue = new Map(sampleAnnos.map((a) => [a.cfi, a]));

  const view = {
    book: { sections: [{}, {}, {}] },
    addAnnotation: async (payload, remove = false) => {
      added.push({ payload, remove });
    },
    getCFI: (index, range) => `epubcfi(idx=${index}:${range.tag})`,
    goTo: async (loc) => { went.push(loc); },
    init: async (opts) => { inits.push(opts); },
    resolveNavigation: (cfi) => {
      if (cfi === "sync-ok") return { index: 1 };
      if (cfi === "sync-null-idx") return { index: null };
      if (cfi === "sync-oob") return { index: 5 };
      if (cfi === "sync-throw") throw new Error("bad cfi");
      if (cfi === "async-ok") return Promise.resolve({ index: 2 });
      if (cfi === "async-reject") return Promise.reject(new Error("async bad"));
      return null;
    },
    clearSearch: () => { clearSearchCalls++; },
    search: (opts) => {
      const items = [
        { progress: 0.5 },
        {
          label: "Chapter 1",
          subitems: [
            { cfi: "c1", excerpt: { pre: "a ", match: "foo", post: " b" } },
            { cfi: "c2", excerpt: { pre: "c ", match: "foo", post: " d" } },
          ],
        },
        "done",
      ];
      let i = 0;
      return {
        [Symbol.asyncIterator]() { return this; },
        async next() {
          if (i >= items.length) return { done: true };
          return { value: items[i++], done: false };
        },
        async return() {
          iterReturnCalls++;
          return { done: true };
        },
      };
    },
  };

  const fmt = createReaderFormat({
    ext: "epub",
    isFixedLayout: false,
    view,
    Overlayer,
    getAnnotations: () => sampleAnnos,
    getAnnotationByValue: (v) => byValue.get(v),
  });

  fmt.drawAnnotation(sampleAnnos[0]);
  fmt.removeAnnotation(sampleAnnos[0].cfi);
  fmt.redrawAnnotation(sampleAnnos[0]);
  fmt.clearAllAnnotations(sampleAnnos);
  await fmt.syncAllAnnotations(sampleAnnos);
  assert.equal(added.some((x) => x.remove && x.payload.value === "epubcfi(/6/2!/4/6)"), false, "bookmarks skipped");
  assert.equal(added[0].remove, false);
  assert.deepEqual(added[0].payload, { value: "epubcfi(/6/2!/4/2)", key: "anno:1", color: "green", note: "my note" });
  assert.equal(added[1].remove, true);
  assert.deepEqual(added[1].payload, { value: "epubcfi(/6/2!/4/2)" });
  assert.equal(added[2].remove, true);
  assert.deepEqual(added[2].payload, { value: "epubcfi(/6/2!/4/2)", key: "anno:1" });
  assert.equal(added[3].remove, false);

  // handleDrawAnnotationEvent
  fmt.handleDrawAnnotationEvent({
    annotation: { value: sampleAnnos[0].cfi, color: "green", note: "inline" },
    draw: (fn, opts) => drawn.push({ fn, opts }),
  });
  fmt.handleDrawAnnotationEvent({
    annotation: { value: sampleAnnos[1].cfi },
    draw: (fn, opts) => drawn.push({ fn, opts }),
  });
  fmt.handleDrawAnnotationEvent({
    annotation: { value: "unknown" },
    draw: (fn, opts) => drawn.push({ fn, opts }),
  });
  assert.deepEqual(drawn, [
    { fn: "HL", opts: { color: "green" } },
    { fn: "UL", opts: { color: "currentColor" } },
    { fn: "HL", opts: { color: "yellow" } },
  ]);

  // handleCreateOverlay re-adds non-bookmark annotations
  added.length = 0;
  fmt.handleCreateOverlay(sampleAnnos);
  assert.equal(added.length, 2);

  // Duplicate-CFI Book Club annotations use distinct overlay keys and independent removal
  const sharedCfi = "epubcfi(/6/2!/4/8)";
  const clubPair = [
    { id: 101, cfi: sharedCfi, color: "blue", note: "Alice note", kind: "highlight" },
    { id: 102, cfi: sharedCfi, color: "yellow", note: "Bob note", kind: "highlight" },
  ];
  added.length = 0;
  await fmt.syncAllAnnotations(clubPair);
  assert.equal(added.length, 2);
  assert.equal(added[0].payload.value, sharedCfi);
  assert.equal(added[1].payload.value, sharedCfi);
  assert.notEqual(added[0].payload.key, added[1].payload.key, "same-CFI annotations must have distinct overlay keys");
  added.length = 0;
  fmt.removeAnnotation(clubPair[0]);
  assert.deepEqual(added[0], { payload: { value: sharedCfi, key: "anno:101" }, remove: true });

  // onSectionLoad / renderPage are safe no-ops on reflow
  fmt.onSectionLoad(null, 0);
  fmt.renderPage(null, 0);

  // captureSelection & jumpToAnnotation
  assert.deepEqual(fmt.captureSelection({ index: 2 }, { tag: "r1" }), { cfi: "epubcfi(idx=2:r1)" });
  await fmt.jumpToAnnotation("epubcfi(/6/2!/4/2)");
  await fmt.jumpToAnnotation("pdf:p1:o0:5");
  assert.deepEqual(went, ["epubcfi(/6/2!/4/2)", { index: 1 }]);

  // openAtDeepLink (sync, null index, oob, throw, async ok, async reject, missing resolveNavigation)
  inits.length = 0;
  assert.deepEqual(await fmt.openAtDeepLink("sync-ok", "fallback"), { jumped: true });
  assert.deepEqual(await fmt.openAtDeepLink("sync-null-idx", "fallback"), { jumped: true });
  assert.deepEqual(await fmt.openAtDeepLink("sync-oob", "fallback"), { jumped: false });
  assert.deepEqual(await fmt.openAtDeepLink("sync-throw", "fallback"), { jumped: false });
  assert.deepEqual(await fmt.openAtDeepLink("async-ok", "fallback"), { jumped: true });
  assert.deepEqual(await fmt.openAtDeepLink("async-reject", "fallback"), { jumped: false });
  assert.deepEqual(inits, [
    { lastLocation: "sync-ok" },
    { lastLocation: "sync-null-idx" },
    { lastLocation: "fallback" },
    { lastLocation: "fallback" },
    { lastLocation: "async-ok" },
    { lastLocation: "fallback" },
  ]);

  const noResolveFmt = createReaderFormat({
    ext: "epub",
    isFixedLayout: false,
    view: { init: async (opts) => inits.push(opts) },
  });
  inits.length = 0;
  assert.deepEqual(await noResolveFmt.openAtDeepLink("any-cfi", "fb"), { jumped: true });
  assert.deepEqual(inits, [{ lastLocation: "any-cfi" }]);

  // search + results + progress + goTo
  const progresses = [];
  const results = [];
  const summary = await fmt.search("foo", {
    onProgress: (p) => progresses.push(p),
    onResult: (r) => results.push(r),
  });
  assert.deepEqual(summary, { count: 2, capped: false });
  assert.deepEqual(progresses, [0.5]);
  assert.equal(results.length, 2);
  assert.equal(results[0].label, "Chapter 1");
  assert.equal(results[1].label, "");
  assert.equal(results[0].pre, "a ");
  assert.equal(results[0].match, "foo");
  assert.equal(results[0].post, " b");
  await results[0].goTo();
  assert.equal(went[went.length - 1], "c1");

  // search cancellation via isCancelled invokes iter.return()
  const cancelledRes = await fmt.search("foo", {
    isCancelled: () => true,
  });
  assert.equal(cancelledRes.count, 0);
  assert.ok(iterReturnCalls >= 1, "cancelled search must call iter.return()");

  // clearSearch cancels active iter and calls view.clearSearch()
  const slowIter = {
    [Symbol.asyncIterator]() { return this; },
    async next() {
      return new Promise(() => {});
    },
    async return() {
      iterReturnCalls++;
      return { done: true };
    },
  };
  const beforeReturn = iterReturnCalls;
  const slowFmt = createReaderFormat({
    ext: "epub",
    isFixedLayout: false,
    view: { search: () => slowIter, clearSearch: () => { clearSearchCalls++; } },
    Overlayer,
  });
  slowFmt.search("hang");
  slowFmt.clearSearch();
  assert.equal(iterReturnCalls, beforeReturn + 1, "clearSearch must call active iter.return()");
  assert.ok(clearSearchCalls >= 1);
}

// 4. PDF adapter behavior
{
  const makePageDoc = (text) => {
    const textLayer = new MockEl("div", "textLayer");
    const span = new MockEl("span");
    const t = new MockText(text);
    span.append(t);
    textLayer.append(span);
    const doc = makeMockDoc(textLayer);
    return { doc, textLayer, textNode: t };
  };

  const p0 = makePageDoc("Hello world hello again");
  const p1 = makePageDoc("Second page hello");
  const opened = [];
  const went = [];
  const inits = [];
  let clearSearchCalls = 0;

  let annos = [
    { id: 10, cfi: "pdf:p0:o0:5", color: "blue", note: "greet", kind: "highlight" },
    { id: 11, cfi: "pdf:p0:o6:11", color: "yellow", note: "", kind: "bookmark" },
    { id: 12, cfi: "pdf:p1:o0:6", color: "red", note: "", kind: "underline" },
  ];

  const view = {
    book: {
      sections: [{}, {}],
      getPageText: async (i) => (i === 0 ? "Hello world hello again" : "Second page hello"),
    },
    renderer: {
      getContents: () => [{ doc: p0.doc, index: 0 }],
    },
    goTo: async (loc) => { went.push(loc); },
    init: async (opts) => { inits.push(opts); },
    clearSearch: () => { clearSearchCalls++; },
  };

  const fmt = createReaderFormat({
    ext: "pdf",
    isFixedLayout: true,
    view,
    getAnnotations: () => annos,
    onOpenAnnotation: (a) => opened.push(a),
  });

  // onSectionLoad renders immediately & listens for pdf-text-rendered
  fmt.onSectionLoad(p0.doc, 0);
  let hlMarks = p0.textLayer.querySelectorAll("mark.bp-pdf-hl");
  assert.equal(hlMarks.length, 1, "bookmark must be skipped");
  assert.equal(hlMarks[0].className, "bp-pdf-hl bp-pdf-hl-blue");
  assert.equal(hlMarks[0].dataset.annoId, "10");
  assert.equal(hlMarks[0].title, "greet");

  // Click handler respects selection collapse
  let stopped = false;
  p0.doc.selection = { isCollapsed: false };
  hlMarks[0].dispatchEvent("click", { stopPropagation: () => { stopped = true; } });
  assert.equal(opened.length, 0);
  assert.equal(stopped, false);

  p0.doc.selection = { isCollapsed: true };
  hlMarks[0].dispatchEvent("click", { stopPropagation: () => { stopped = true; } });
  assert.equal(opened.length, 1);
  assert.equal(opened[0].id, 10);
  assert.equal(stopped, true);

  // Adding an annotation & calling drawAnnotation redraws visible pages via pdf-text-rendered/redraw
  annos = [
    ...annos,
    { id: 13, cfi: "pdf:p0:o6:11", color: "green", note: "", kind: "highlight" },
  ];
  fmt.drawAnnotation(annos[3]);
  assert.equal(p0.textLayer.querySelectorAll("mark.bp-pdf-hl").length, 2);

  // Re-trigger via pdf-text-rendered
  annos = annos.slice(0, 3);
  p0.doc.dispatchEvent("pdf-text-rendered");
  assert.equal(p0.textLayer.querySelectorAll("mark.bp-pdf-hl").length, 1);

  // remove/redraw/clear/sync redraw visible pages safely
  annos = [];
  fmt.clearAllAnnotations();
  assert.equal(p0.textLayer.querySelectorAll("mark.bp-pdf-hl").length, 0);
  annos = [{ id: 10, cfi: "pdf:p0:o0:5", color: "blue", note: "greet", kind: "highlight" }];
  await fmt.syncAllAnnotations();
  assert.equal(p0.textLayer.querySelectorAll("mark.bp-pdf-hl").length, 1);
  fmt.removeAnnotation("pdf:p0:o0:5");
  fmt.redrawAnnotation(annos[0]);
  fmt.handleDrawAnnotationEvent({ annotation: { value: "x" }, draw: () => assert.fail("no-op on pdf") });
  fmt.handleCreateOverlay(annos);

  // captureSelection
  const selPage = makePageDoc("abcdef");
  assert.deepEqual(
    fmt.captureSelection(
      { doc: selPage.doc, index: 2 },
      { startContainer: selPage.textNode, startOffset: 1, endContainer: selPage.textNode, endOffset: 4 },
    ),
    { cfi: "pdf:p2:o1:4" },
  );
  assert.equal(fmt.captureSelection({ doc: selPage.doc, index: null }, {}), null);

  // jumpToAnnotation
  await fmt.jumpToAnnotation("pdf:p1:o0:6");
  await fmt.jumpToAnnotation("fallback-loc");
  assert.deepEqual(went, [{ index: 1 }, "fallback-loc"]);

  // openAtDeepLink bounds check + error recovery
  inits.length = 0; went.length = 0;
  assert.deepEqual(await fmt.openAtDeepLink("pdf:p1:o0:4", "saved"), { jumped: true });
  assert.deepEqual(inits, [{ lastLocation: "saved" }]);
  assert.deepEqual(went, [{ index: 1 }]);

  inits.length = 0; went.length = 0;
  assert.deepEqual(await fmt.openAtDeepLink("pdf:p2:o0:4", "saved"), { jumped: false });
  assert.deepEqual(await fmt.openAtDeepLink("epubcfi(/6/2)", "saved"), { jumped: false });
  assert.deepEqual(inits, [{ lastLocation: "saved" }, { lastLocation: "saved" }]);
  assert.deepEqual(went, []);

  // Failed jump must NOT double-init view.init
  {
    const initCalls = [];
    const failingJumpFmt = createReaderFormat({
      ext: "pdf",
      isFixedLayout: true,
      view: {
        book: { sections: [{}, {}] },
        init: async (opts) => { initCalls.push(opts); },
        goTo: async () => { throw new Error("jump failed"); },
      },
    });
    assert.deepEqual(await failingJumpFmt.openAtDeepLink("pdf:p1:o0:4", "saved"), { jumped: false });
    assert.deepEqual(initCalls, [{ lastLocation: "saved" }]);
  }

  // Failed view.init returns { jumped: false } cleanly without double-init or goTo
  {
    const initCalls = [];
    const goCalls = [];
    const failingInitFmt = createReaderFormat({
      ext: "pdf",
      isFixedLayout: true,
      view: {
        book: { sections: [{}, {}] },
        init: async (opts) => { initCalls.push(opts); throw new Error("init failed"); },
        goTo: async (loc) => { goCalls.push(loc); },
      },
    });
    assert.deepEqual(await failingInitFmt.openAtDeepLink("pdf:p0:o0:4", "saved"), { jumped: false });
    assert.deepEqual(initCalls, [{ lastLocation: "saved" }]);
    assert.deepEqual(goCalls, []);
  }

  // Non-pdf:p... deep link (e.g. epubcfi bookmark on PDF) via view.resolveNavigation
  {
    const navInits = [];
    const navWent = [];
    const navPdfFmt = createReaderFormat({
      ext: "pdf",
      isFixedLayout: true,
      view: {
        book: { sections: [{}, {}] },
        init: async (opts) => { navInits.push(opts); },
        goTo: async (loc) => { navWent.push(loc); },
        resolveNavigation: (cfi) => {
          if (cfi === "epubcfi(sync-ok)") return { index: 1 };
          if (cfi === "epubcfi(sync-null)") return { index: null };
          if (cfi === "epubcfi(sync-oob)") return { index: 5 };
          if (cfi === "epubcfi(sync-throw)") throw new Error("bad nav");
          if (cfi === "epubcfi(async-ok)") return Promise.resolve({ index: 0 });
          if (cfi === "epubcfi(async-reject)") return Promise.reject(new Error("async bad"));
          return null;
        },
      },
    });
    assert.deepEqual(await navPdfFmt.openAtDeepLink("epubcfi(sync-ok)", "saved"), { jumped: true });
    assert.deepEqual(await navPdfFmt.openAtDeepLink("epubcfi(sync-null)", "saved"), { jumped: true });
    assert.deepEqual(await navPdfFmt.openAtDeepLink("epubcfi(sync-oob)", "saved"), { jumped: false });
    assert.deepEqual(await navPdfFmt.openAtDeepLink("epubcfi(sync-throw)", "saved"), { jumped: false });
    assert.deepEqual(await navPdfFmt.openAtDeepLink("epubcfi(async-ok)", "saved"), { jumped: true });
    assert.deepEqual(await navPdfFmt.openAtDeepLink("epubcfi(async-reject)", "saved"), { jumped: false });
    assert.deepEqual(navInits, [
      { lastLocation: "saved" },
      { lastLocation: "saved" },
      { lastLocation: "saved" },
      { lastLocation: "saved" },
      { lastLocation: "saved" },
      { lastLocation: "saved" },
    ]);
    assert.deepEqual(navWent, ["epubcfi(sync-ok)", "epubcfi(sync-null)", "epubcfi(async-ok)"]);
  }

  // search highlights visible page, labels first hit per page, reports progress, goTo re-highlights
  const progresses = [];
  const results = [];
  const summary = await fmt.search("hello", {
    onProgress: (p) => progresses.push(p),
    onResult: (r) => results.push(r),
  });
  assert.deepEqual(summary, { count: 3, capped: false });
  assert.deepEqual(progresses, [0.5, 1]);
  assert.equal(results.length, 3);
  assert.equal(results[0].label, "Page 1");
  assert.equal(results[1].label, "");
  assert.equal(results[2].label, "Page 2");
  assert.equal(p0.textLayer.querySelectorAll("mark.bp-pdf-search").length, 2);

  // clearSearch wipes marks and calls view.clearSearch
  fmt.clearSearch();
  assert.equal(clearSearchCalls, 1);
  assert.equal(p0.textLayer.querySelectorAll("mark.bp-pdf-search").length, 0);

  // Clicking a search result's goTo re-activates highlight query and navigates
  await results[2].goTo();
  assert.deepEqual(went[went.length - 1], { index: 1 });
  assert.equal(p0.textLayer.querySelectorAll("mark.bp-pdf-search").length, 2);
  fmt.clearSearch();

  // Search cap at 200 matches & per-page highlight cap at 100
  const manyText = Array(250).fill("hit").join(" ");
  const manyPage = makePageDoc(manyText);
  const cappedFmt = createReaderFormat({
    ext: "pdf",
    isFixedLayout: true,
    view: {
      book: { sections: [{}], getPageText: async () => manyText },
      renderer: { getContents: () => [{ doc: manyPage.doc, index: 0 }] },
      goTo: async () => {},
    },
  });
  const cappedRes = await cappedFmt.search("hit");
  assert.deepEqual(cappedRes, { count: 200, capped: true });
  assert.equal(manyPage.textLayer.querySelectorAll("mark.bp-pdf-search").length, 100);
}

// 5. Noop adapter & Fixed-image adapter (e.g. CBZ) safe no-ops
{
  const noopDefault = createNoopFormat();
  assert.equal(noopDefault.kind, "none");
  assert.equal(noopDefault.isPdf, false);
  assert.equal(noopDefault.supportsAnnotations, false);
  assert.equal(noopDefault.supportsBookmarks, false);
  assert.equal(noopDefault.supportsSearch, false);
  assert.equal(noopDefault.captureSelection({}, {}), null);
  assert.deepEqual(await noopDefault.openAtDeepLink("t", "fb"), { jumped: false });
  assert.deepEqual(await noopDefault.search("q"), { count: 0, capped: false });
  const noopPdf = createNoopFormat({ isPdf: true });
  assert.equal(noopPdf.isPdf, true);

  const inits = [];
  const went = [];
  const fmt = createReaderFormat({
    ext: "cbz",
    isFixedLayout: true,
    view: {
      book: { sections: [{}, {}, {}, {}] },
      init: async (opts) => inits.push(opts),
      goTo: async (target) => went.push(target),
      resolveNavigation: (t) => (t === "epubcfi(/6/6!)" ? { index: 2 } : null),
    },
  });
  assert.equal(parseCbzPageIndex("cbz:p0"), 0);
  assert.equal(parseCbzPageIndex("cbz:p3"), 3);
  assert.equal(parseCbzPageIndex("epubcfi(/6/2!)"), 0);
  assert.equal(parseCbzPageIndex("epubcfi(/6/6!)"), 2);
  assert.equal(parseCbzPageIndex("epubcfi(/6/3!)"), null);
  assert.equal(parseCbzPageIndex("invalid"), null);

  fmt.drawAnnotation({ cfi: "x", kind: "highlight" });
  fmt.removeAnnotation("x");
  fmt.redrawAnnotation({ cfi: "x" });
  fmt.clearAllAnnotations([{ cfi: "x" }]);
  await fmt.syncAllAnnotations([{ cfi: "x" }]);
  fmt.handleDrawAnnotationEvent({ annotation: { value: "x" }, draw: () => assert.fail("no-op") });
  fmt.handleCreateOverlay([{ cfi: "x" }]);
  fmt.onSectionLoad(null, 0);
  fmt.renderPage(null, 0);
  assert.equal(fmt.captureSelection({ index: 0 }, {}), null);
  assert.deepEqual(await fmt.openAtDeepLink("target", "fallback"), { jumped: false });
  assert.deepEqual(inits, [{ lastLocation: "fallback" }]);
  assert.deepEqual(await fmt.openAtDeepLink("cbz:p2", "fallback"), { jumped: true });
  assert.deepEqual(went.at(-1), { index: 2 });
  assert.deepEqual(await fmt.openAtDeepLink("cbz:p99", "fallback"), { jumped: false });
  assert.deepEqual(await fmt.openAtDeepLink("epubcfi(/6/6!)", "fallback"), { jumped: true });
  assert.deepEqual(went.at(-1), { index: 2 });
  await fmt.jumpToAnnotation("cbz:p1");
  assert.deepEqual(went.at(-1), { index: 1 });
  await fmt.jumpToAnnotation("epubcfi(/6/8!)");
  assert.deepEqual(went.at(-1), { index: 3 });
  assert.deepEqual(await fmt.search("anything"), { count: 0, capped: false });
  fmt.clearSearch();
}

console.log("test_reader_format.mjs: PASS");
