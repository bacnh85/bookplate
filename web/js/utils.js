/* Shared frontend utility helpers. */

export const lsGet = (k) => { try { return localStorage.getItem(k); } catch { return null; } };
export const lsSet = (k, v) => { try { localStorage.setItem(k, v); } catch {} };

export const fmtBytes = (n) => n == null ? "" : n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB`
  : n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB` : `${Math.round(n / 1e3)} kB`;

export const safeHttpUrl = (u) => (/^https?:\/\//i.test(String(u || "")) ? String(u) : "");

export function toast(msg, kind = "info") {
  const box = document.querySelector("#toast-region");
  if (!box) return;
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.setAttribute("role", kind === "error" ? "alert" : "status");
  el.textContent = msg;
  const drop = () => {
    el.remove();
    if (!box.childElementCount) { try { box.hidePopover?.(); } catch {} }
  };
  el.onclick = drop;
  box.append(el);
  try { box.showPopover?.(); } catch {}
  setTimeout(drop, 3500);
}

const PDF_CFI_RE = /^pdf:p(\d+):o(\d+):(\d+)$/;
const PDF_HL_COLORS = new Set(["yellow", "green", "blue", "red"]);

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

export function nextSeriesNumber(books) {
  const nums = (books || [])
    .map((b) => (b && b.series_index != null && b.series_index !== "" ? Number(b.series_index) : NaN))
    .filter((n) => Number.isFinite(n) && n > 0);
  if (!nums.length) return null;
  const ints = new Set(nums.map((n) => Math.floor(n)).filter((n) => n >= 1));
  if (!ints.size) return 1;
  const maxInt = Math.max(...ints);
  for (let i = 1; i <= maxInt; i++) {
    if (!ints.has(i)) return i;
  }
  return maxInt + 1;
}
