/* Reader Format adapters (reflow/Overlayer, pdf/textLayer, fixed-image).
   Re-homes PDF-specific locator, highlight, search, and textLayer helpers. */

const PDF_CFI_RE = /^pdf:p(\d+):o(\d+):(\d+)$/;
const CBZ_CFI_RE = /^cbz:p(\d+)$/;
const FAKE_CFI_RE = /^epubcfi\(\/6\/(\d+)!\)$/;
const PDF_HL_COLORS = new Set(["yellow", "green", "blue", "red"]);

export function parseCbzPageIndex(cfi) {
  const s = String(cfi || "").trim();
  const m = CBZ_CFI_RE.exec(s);
  if (m) return Number(m[1]);
  const f = FAKE_CFI_RE.exec(s);
  if (f) {
    const n = Number(f[1]);
    return n >= 2 && n % 2 === 0 ? (n / 2) - 1 : null;
  }
  return null;
}

export function parsePdfCfi(cfi) {
  const m = PDF_CFI_RE.exec(String(cfi || ""));
  if (!m) return null;
  const index = Number(m[1]), start = Number(m[2]), end = Number(m[3]);
  return end > start ? { index, start, end } : null;
}

export function pdfHighlightClass(color, kind) {
  if (kind === "underline" || color === "under") return "bp-pdf-hl bp-pdf-hl-under";
  const safe = PDF_HL_COLORS.has(color) ? color : "yellow";
  return `bp-pdf-hl bp-pdf-hl-${safe}`;
}

export function buildPdfSearchRegex(query) {
  const q = String(query || "").trim();
  if (!q) return null;
  const pat = q.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/\s+/g, "\\s+");
  return pat ? new RegExp(pat, "gi") : null;
}

export function getPdfTextOffset(textLayer, range) {
  if (!textLayer || !range || !textLayer.contains(range.startContainer) || !textLayer.contains(range.endContainer)) {
    return null;
  }
  const doc = textLayer.ownerDocument;
  const r1 = doc.createRange();
  r1.setStart(textLayer, 0);
  r1.setEnd(range.startContainer, range.startOffset);
  const r2 = doc.createRange();
  r2.setStart(textLayer, 0);
  r2.setEnd(range.endContainer, range.endOffset);
  const start = r1.toString().length;
  const end = r2.toString().length;
  return end > start ? { start, end } : null;
}

export function wrapPdfTextSpan(textLayer, start, end, makeMark) {
  const doc = textLayer.ownerDocument;
  const walker = doc.createTreeWalker(textLayer, 4 /* NodeFilter.SHOW_TEXT */);
  const slices = [];
  let pos = 0;
  let node;
  while ((node = walker.nextNode())) {
    if (node.parentElement?.closest?.(".endOfContent")) continue;
    const len = node.nodeValue.length;
    const nodeStart = pos;
    const nodeEnd = pos + len;
    pos = nodeEnd;
    if (nodeEnd <= start) continue;
    if (nodeStart >= end) break;
    slices.push({
      node,
      from: Math.max(0, start - nodeStart),
      to: Math.min(len, end - nodeStart),
    });
  }
  for (const { node: textNode, from, to } of slices) {
    if (to <= from) continue;
    let target = textNode;
    if (from > 0) target = target.splitText(from);
    if (to - from < target.nodeValue.length) target.splitText(to - from);
    const mark = makeMark();
    target.parentNode.replaceChild(mark, target);
    mark.appendChild(target);
  }
}

function jumpWithView(view, cfi) {
  const p = parsePdfCfi(cfi);
  if (p) return view?.goTo?.({ index: p.index });
  return view?.goTo?.(cfi);
}

function cancelIterator(iter) {
  try {
    const res = iter?.return?.();
    if (res && typeof res.catch === "function") res.catch(() => {});
  } catch {}
}

export function createReflowFormat({
  view,
  Overlayer,
  getAnnotations = () => [],
  getAnnotationByValue = () => null,
} = {}) {
  let activeIter = null;

  const annoKey = (anno) => (anno && typeof anno === "object" && anno.id != null ? `anno:${anno.id}` : undefined);

  const drawPayload = (anno) => {
    const payload = { value: anno.cfi, color: anno.color, note: anno.note };
    const key = annoKey(anno);
    if (key) payload.key = key;
    return payload;
  };

  const removePayload = (annoOrCfi) => {
    if (annoOrCfi && typeof annoOrCfi === "object") {
      const payload = { value: annoOrCfi.cfi };
      const key = annoKey(annoOrCfi);
      if (key) payload.key = key;
      return payload;
    }
    return { value: annoOrCfi };
  };

  const drawAnnotation = (anno) => {
    if (!anno || anno.kind === "bookmark") return;
    try {
      const res = view?.addAnnotation?.(drawPayload(anno));
      if (res && typeof res.catch === "function") res.catch(() => {});
    } catch {}
  };

  const removeAnnotation = (annoOrCfi) => {
    try {
      const res = view?.addAnnotation?.(removePayload(annoOrCfi), true);
      if (res && typeof res.catch === "function") res.catch(() => {});
    } catch {}
  };

  const redrawAnnotation = (anno) => {
    if (!anno) return;
    removeAnnotation(anno);
    drawAnnotation(anno);
  };

  const forEachHighlight = (items, fn) => {
    for (const a of (items ?? getAnnotations() ?? [])) {
      if (a.kind !== "bookmark") fn(a);
    }
  };

  const clearAllAnnotations = (items) => {
    forEachHighlight(items, (a) => removeAnnotation(a));
  };

  const syncAllAnnotations = async (items) => {
    const list = [];
    forEachHighlight(items, (a) => list.push(a));
    for (const a of list) {
      try { await view?.addAnnotation?.(drawPayload(a)); } catch {}
    }
  };

  const handleDrawAnnotationEvent = (detail) => {
    const { draw, annotation } = detail || {};
    if (!draw || !annotation) return;
    const a = annotation.note != null
      ? annotation
      : (getAnnotationByValue?.(annotation.key ?? annotation.value) ?? getAnnotationByValue?.(annotation.value));
    if (a?.kind === "underline" || a?.color === "under") {
      draw(Overlayer?.underline, { color: "currentColor" });
    } else {
      draw(Overlayer?.highlight, { color: a?.color || "yellow" });
    }
  };

  const handleCreateOverlay = (items) => {
    forEachHighlight(items, drawAnnotation);
  };

  const captureSelection = (entry, range) => {
    if (!entry || !range || typeof view?.getCFI !== "function") return null;
    const cfi = view.getCFI(entry.index, range);
    return cfi ? { cfi } : null;
  };

  const jumpToAnnotation = (cfi) => jumpWithView(view, cfi);

  const openAtDeepLink = async (targetCfi, fallbackCfi) => {
    try {
      if (typeof view?.resolveNavigation === "function") {
        let resolved = null;
        try {
          resolved = await Promise.resolve(view.resolveNavigation(targetCfi));
        } catch {
          resolved = null;
        }
        const totalSections = view.book?.sections?.length || 0;
        const inBounds = resolved && (resolved.index == null || (resolved.index >= 0 && resolved.index < totalSections));
        if (inBounds) {
          await view.init({ lastLocation: targetCfi });
          return { jumped: true };
        }
        await view.init({ lastLocation: fallbackCfi });
        return { jumped: false };
      }
      await view.init({ lastLocation: targetCfi });
      return { jumped: true };
    } catch {
      try { await view?.init?.({ lastLocation: fallbackCfi }); } catch {}
      return { jumped: false };
    }
  };

  const search = async (query, { onProgress, onResult, isCancelled } = {}) => {
    const q = String(query || "").trim();
    if (!q || typeof view?.search !== "function") return { count: 0, capped: false };
    cancelIterator(activeIter);
    const iter = view.search({ query: q, draw: Overlayer?.highlight, drawOptions: { color: "orange" } });
    activeIter = iter;
    let count = 0;
    try {
      for await (const result of iter) {
        if (activeIter !== iter || isCancelled?.()) {
          cancelIterator(iter);
          if (activeIter === iter) activeIter = null;
          return { count, capped: false };
        }
        if (result === "done") break;
        if (result.progress != null) {
          onProgress?.(result.progress);
          continue;
        }
        const sectionLabel = result.label || "";
        let firstInSection = true;
        for (const sub of (result.subitems || [])) {
          count++;
          onResult?.({
            label: sectionLabel && firstInSection ? sectionLabel : "",
            pre: sub.excerpt?.pre ?? "",
            match: sub.excerpt?.match ?? "",
            post: sub.excerpt?.post ?? "",
            goTo: () => view.goTo(sub.cfi),
          });
          firstInSection = false;
        }
      }
    } finally {
      if (activeIter === iter) activeIter = null;
    }
    return { count, capped: false };
  };

  const clearSearch = () => {
    if (activeIter) {
      const iter = activeIter;
      activeIter = null;
      cancelIterator(iter);
    }
    view?.clearSearch?.();
  };

  return {
    kind: "reflow",
    isPdf: false,
    supportsAnnotations: true,
    supportsBookmarks: true,
    supportsSearch: true,
    drawAnnotation,
    removeAnnotation,
    redrawAnnotation,
    clearAllAnnotations,
    syncAllAnnotations,
    handleDrawAnnotationEvent,
    handleCreateOverlay,
    onSectionLoad: () => {},
    renderPage: () => {},
    captureSelection,
    jumpToAnnotation,
    openAtDeepLink,
    search,
    clearSearch,
  };
}

export function createPdfFormat({
  view,
  getAnnotations = () => [],
  onOpenAnnotation = () => {},
} = {}) {
  let pdfSearchQuery = "";

  const renderPage = (doc, pageIndex) => {
    if (!doc || pageIndex == null) return;
    const textLayer = doc.querySelector?.(".textLayer");
    if (!textLayer) return;
    for (const mark of textLayer.querySelectorAll("mark.bp-pdf-hl, mark.bp-pdf-search")) {
      mark.replaceWith(...mark.childNodes);
    }
    textLayer.normalize?.();

    for (const a of (getAnnotations() ?? [])) {
      if (a.kind === "bookmark") continue;
      const parsed = parsePdfCfi(a.cfi);
      if (!parsed || parsed.index !== pageIndex) continue;
      const cls = pdfHighlightClass(a.color, a.kind);
      wrapPdfTextSpan(textLayer, parsed.start, parsed.end, () => {
        const m = doc.createElement("mark");
        m.className = cls;
        m.dataset.annoId = String(a.id);
        if (a.note) m.title = a.note;
        m.addEventListener("click", (ev) => {
          const sel = doc.getSelection?.();
          if (sel && !sel.isCollapsed) return;
          ev.stopPropagation();
          onOpenAnnotation?.(a);
        });
        return m;
      });
    }

    const re = buildPdfSearchRegex(pdfSearchQuery);
    if (re) {
      const fullText = textLayer.textContent || "";
      let m;
      let hits = 0;
      while ((m = re.exec(fullText)) && hits < 100) {
        if (!m[0].length) {
          re.lastIndex++;
          continue;
        }
        hits++;
        wrapPdfTextSpan(textLayer, m.index, m.index + m[0].length, () => {
          const el = doc.createElement("mark");
          el.className = "bp-pdf-search";
          return el;
        });
      }
    }
  };

  const redrawVisible = () => {
    if (!view?.renderer?.getContents) return;
    for (const { doc, index } of view.renderer.getContents()) {
      if (doc && index != null) renderPage(doc, index);
    }
  };

  const onSectionLoad = (doc, index) => {
    if (!doc) return;
    doc.addEventListener?.("pdf-text-rendered", () => renderPage(doc, index));
    renderPage(doc, index);
  };

  const captureSelection = (entry, range) => {
    if (!entry || entry.index == null || !entry.doc || !range) return null;
    const textLayer = entry.doc.querySelector?.(".textLayer");
    const off = getPdfTextOffset(textLayer, range);
    if (!off) return null;
    return { cfi: `pdf:p${entry.index}:o${off.start}:${off.end}` };
  };

  const jumpToAnnotation = (cfi) => jumpWithView(view, cfi);

  const openAtDeepLink = async (targetCfi, fallbackCfi) => {
    try {
      await view.init({ lastLocation: fallbackCfi });
    } catch {
      return { jumped: false };
    }
    const totalPages = view?.book?.sections?.length || 0;
    const p = parsePdfCfi(targetCfi);
    let canJump = false;
    if (p) {
      canJump = p.index >= 0 && p.index < totalPages;
    } else if (targetCfi && typeof view?.resolveNavigation === "function") {
      let resolved = null;
      try {
        resolved = await Promise.resolve(view.resolveNavigation(targetCfi));
      } catch {
        resolved = null;
      }
      canJump = Boolean(resolved && (resolved.index == null || (resolved.index >= 0 && resolved.index < totalPages)));
    }
    if (!canJump) return { jumped: false };
    try {
      await jumpToAnnotation(targetCfi);
      return { jumped: true };
    } catch {
      return { jumped: false };
    }
  };

  const search = async (query, { onProgress, onResult, isCancelled } = {}) => {
    const q = String(query || "").trim();
    if (!q || typeof view?.book?.getPageText !== "function") return { count: 0, capped: false };
    pdfSearchQuery = q;
    redrawVisible();
    const total = view.book.sections?.length || 0;
    const qLow = q.toLowerCase();
    let count = 0;
    let capped = false;
    for (let i = 0; i < total; i++) {
      if (isCancelled?.()) return { count, capped };
      const text = await view.book.getPageText(i);
      if (isCancelled?.()) return { count, capped };
      const low = text.toLowerCase();
      let idx = 0;
      let firstOnPage = true;
      while ((idx = low.indexOf(qLow, idx)) !== -1 && count < 200) {
        count++;
        const pre = text.slice(Math.max(0, idx - 36), idx);
        const match = text.slice(idx, idx + q.length);
        const post = text.slice(idx + q.length, idx + q.length + 36);
        onResult?.({
          label: firstOnPage ? `Page ${i + 1}` : "",
          pre,
          match,
          post,
          goTo: async () => {
            pdfSearchQuery = q;
            await view.goTo({ index: i });
            redrawVisible();
          },
        });
        firstOnPage = false;
        idx += Math.max(1, q.length);
      }
      if (count >= 200) {
        capped = true;
        onProgress?.(1);
        break;
      }
      onProgress?.((i + 1) / Math.max(1, total));
    }
    return { count, capped };
  };

  const clearSearch = () => {
    pdfSearchQuery = "";
    view?.clearSearch?.();
    redrawVisible();
  };

  return {
    kind: "pdf",
    isPdf: true,
    supportsAnnotations: true,
    supportsBookmarks: true,
    supportsSearch: true,
    drawAnnotation: () => redrawVisible(),
    removeAnnotation: () => redrawVisible(),
    redrawAnnotation: () => redrawVisible(),
    clearAllAnnotations: () => redrawVisible(),
    syncAllAnnotations: async () => { redrawVisible(); },
    handleDrawAnnotationEvent: () => {},
    handleCreateOverlay: () => {},
    onSectionLoad,
    renderPage,
    captureSelection,
    jumpToAnnotation,
    openAtDeepLink,
    search,
    clearSearch,
  };
}

export function createNoopFormat({ isPdf = false } = {}) {
  return {
    kind: "none",
    isPdf,
    supportsAnnotations: false,
    supportsBookmarks: false,
    supportsSearch: false,
    drawAnnotation: () => {},
    removeAnnotation: () => {},
    redrawAnnotation: () => {},
    clearAllAnnotations: () => {},
    syncAllAnnotations: async () => {},
    handleDrawAnnotationEvent: () => {},
    handleCreateOverlay: () => {},
    onSectionLoad: () => {},
    renderPage: () => {},
    captureSelection: () => null,
    jumpToAnnotation: () => {},
    openAtDeepLink: async () => ({ jumped: false }),
    search: async () => ({ count: 0, capped: false }),
    clearSearch: () => {},
  };
}

export function createFixedImageFormat({ view } = {}) {
  const jumpToAnnotation = (cfi) => {
    const idx = parseCbzPageIndex(cfi);
    if (idx != null) return view?.goTo?.({ index: idx });
    return view?.goTo?.(cfi);
  };
  return {
    ...createNoopFormat(),
    kind: "fixed-image",
    supportsBookmarks: true,
    jumpToAnnotation,
    openAtDeepLink: async (targetCfi, fallbackCfi) => {
      try {
        await view?.init?.({ lastLocation: fallbackCfi });
      } catch {
        return { jumped: false };
      }
      const totalPages = view?.book?.sections?.length || 0;
      const idx = parseCbzPageIndex(targetCfi);
      let canJump = false;
      if (idx != null) {
        canJump = idx >= 0 && (totalPages === 0 || idx < totalPages);
      } else if (targetCfi && typeof view?.resolveNavigation === "function") {
        let resolved = null;
        try {
          resolved = await Promise.resolve(view.resolveNavigation(targetCfi));
        } catch {
          resolved = null;
        }
        canJump = Boolean(resolved && resolved.index != null && resolved.index >= 0 && resolved.index < totalPages);
      }
      if (!canJump) return { jumped: false };
      try {
        await jumpToAnnotation(targetCfi);
        return { jumped: true };
      } catch {
        return { jumped: false };
      }
    },
  };
}

export function createReaderFormat(opts = {}) {
  const { ext, isFixedLayout } = opts;
  if (ext === "pdf") return createPdfFormat(opts);
  if (isFixedLayout) return createFixedImageFormat(opts);
  return createReflowFormat(opts);
}
