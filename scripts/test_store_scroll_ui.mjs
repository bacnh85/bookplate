import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

const indexHtml = read("web/index.html");
const readerHtml = read("web/reader.html");
const appCss = read("web/app.css");
const appJs = read("web/app.js");
const swJs = read("web/sw.js");

// 1. Runtime unit tests for web/js/store_feed.js
const sf = await import("../web/js/store_feed.js");
assert.equal(sf.STORE_MAX_EMPTY_SKIPS, 3);
assert.equal(sf.validateStoreExt("epub"), "epub");
assert.equal(sf.validateStoreExt("PDF"), "pdf");
assert.equal(sf.validateStoreExt("txt"), "");
assert.equal(sf.validateStoreExt(null), "");

// Dedup: case-insensitive source+ID, MD5, numeric 0 ID, cross-source meta match, null entries
const seen = new Set();
const deduped = sf.filterNewStoreRows([
  null,
  undefined,
  "bad",
  { id: 0, source: "zlibrary", name: "Zero Book", authors: "Alice", extension: "epub" },
  { id: "0", source: "zlibrary", name: "Zero Book", authors: "Alice", extension: "epub" },
  { id: "ABC123", source: "zlibrary", name: "Dune", authors: "Frank Herbert, Brian", extension: "EPUB" },
  { id: "abc123", source: "zlibrary", name: "Dune", authors: "Frank Herbert", extension: "epub" },
  { id: "d41d8cd98f00b204e9800998ecf8427e", source: "libgen", name: "Dune!", authors: "Frank Herbert", extension: "epub" },
  { id: "999", source: "zlibrary", name: "Other", md5: "D41D8CD98F00B204E9800998ECF8427E", extension: "pdf" },
  { id: "777", source: "libgen", name: "Unique Title", authors: "Bob", extension: "pdf" },
], seen);
assert.equal(deduped.length, 3, `expected 3 unique rows, got ${deduped.length}`);
assert.deepEqual(deduped.map((r) => r.name), ["Zero Book", "Dune", "Unique Title"]);

// normalizeTotalPages
assert.equal(sf.normalizeTotalPages(5), 5);
assert.equal(sf.normalizeTotalPages(null), null);
assert.equal(sf.normalizeTotalPages(undefined), null);
assert.equal(sf.normalizeTotalPages(0), null);
assert.equal(sf.normalizeTotalPages(-2), null);
assert.equal(sf.normalizeTotalPages("5"), null);
assert.equal(sf.normalizeTotalPages(1.5), null);

// formatStoreStatus
assert.equal(sf.formatStoreStatus({ query: "", loading: false, page: 0, totalPages: null, resultCount: 0, hasMore: false }), "");
assert.equal(sf.formatStoreStatus({ query: "dune", loading: true, loadingPage: 1, page: 0, totalPages: null, resultCount: 0, hasMore: false }), "Searching…");
assert.equal(sf.formatStoreStatus({ query: "dune", loading: true, loadingPage: 2, page: 1, totalPages: 5, resultCount: 20, hasMore: true }), "20 results · Loading page 2…");
assert.equal(sf.formatStoreStatus({ query: "dune", loading: false, page: 6, totalPages: 5, resultCount: 120, hasMore: true }), "120 results · Page 6");
assert.equal(sf.formatStoreStatus({ query: "dune", loading: false, page: 2, totalPages: 5, resultCount: 40, hasMore: true }), "40 results · Page 2 of 5");
assert.equal(sf.formatStoreStatus({ query: "dune", loading: false, page: 1, totalPages: 1, resultCount: 0, hasMore: false }), "");
assert.equal(sf.formatStoreStatus({ query: "dune", loading: false, page: 1, totalPages: 1, resultCount: 1, hasMore: false }), "1 result · Page 1 of 1");

// formatPartialErrors (including prototype-key safety)
const srcs = { libgen: { label: "LibGen" } };
assert.equal(sf.formatPartialErrors(null, 1, srcs), "");
assert.equal(sf.formatPartialErrors({}, 1, srcs), "");
assert.equal(
  sf.formatPartialErrors({ zlibrary: "timeout", libgen: "503", toString: "weird" }, 3, srcs),
  "Partial results on page 3 — Z-Library: timeout · LibGen: 503 · toString: weird",
);

// 2. Markup: sticky bar, status, footer, sentinel, back-to-top present; old pager removed
for (const id of [
  "store-sticky-bar",
  "store-toolbar",
  "store-chips",
  "store-status",
  "store-feed-footer",
  "store-sentinel",
  "store-top-btn",
]) {
  assert.ok(indexHtml.includes(`id="${id}"`), `index.html missing #${id}`);
}
for (const id of ["store-pager", "store-prev", "store-page", "store-next"]) {
  assert.ok(!indexHtml.includes(`id="${id}"`), `old pager #${id} should be removed from index.html`);
}
const stickyIdx = indexHtml.indexOf('id="store-sticky-bar"');
const sourceCardsIdx = indexHtml.indexOf('id="source-cards"');
assert.ok(sourceCardsIdx > 0 && sourceCardsIdx < stickyIdx, "source-cards must precede #store-sticky-bar");

// Accessibility markup checks
assert.ok(indexHtml.includes('id="zlib-search"') && indexHtml.includes('aria-label="Search Book Store"'),
  "#zlib-search missing aria-label");
assert.ok(indexHtml.includes('id="store-chips" role="group" aria-label="Format filter"'),
  "#store-chips missing role=group / aria-label");
assert.ok(indexHtml.includes('id="store-status" aria-live="polite" aria-atomic="true"') && !/id="store-status"[^>]*hidden/.test(indexHtml),
  "#store-status should stay permanently in the a11y tree");
assert.ok(indexHtml.includes('id="zlib-error" role="alert"'),
  "#zlib-error missing role=alert");

// 3. Stamped asset versions & service worker bump
assert.match(indexHtml, /href="\/app\.css\?v=31"/, "index.html should stamp app.css?v=31");
assert.match(readerHtml, /href="\/app\.css\?v=31"/, "reader.html should stamp app.css?v=31");
const appJsVer = indexHtml.match(/src="\/app\.js\?v=(\d+)"/);
assert.ok(appJsVer && Number(appJsVer[1]) >= 55, "index.html should stamp app.js?v>=55");
const swVer = swJs.match(/const VERSION = "bookplate-v(\d+)";/);
assert.ok(swVer && Number(swVer[1]) >= 17, "sw.js should bump VERSION to bookplate-v>=17");
assert.ok(swJs.includes('"/js/store_feed.js"'), "sw.js must precache /js/store_feed.js");

// 4. CSS rules for sticky header, tablet/mobile scrollable chips, skeletons, animation, back-to-top, touch targets
assert.ok(appCss.includes("body.view-store .content > header"), "CSS missing view-store sticky header rule");
assert.ok(appCss.includes(".store-sticky-bar"), "CSS missing .store-sticky-bar");
assert.ok(appCss.includes("var(--header-h"), "CSS missing --header-h sticky offset");
assert.ok(appCss.includes("var(--top-btn-lift"), "CSS missing --top-btn-lift collision offset");
assert.ok(appCss.includes(".result-row-enter"), "CSS missing .result-row-enter animation");
assert.ok(appCss.includes(".result-row-skeleton"), "CSS missing .result-row-skeleton");
assert.ok(appCss.includes(".store-top-btn"), "CSS missing .store-top-btn");
assert.ok(appCss.includes("@media (max-width: 1024px)"), "CSS missing tablet scrollable chip breakpoint");
assert.ok(appCss.includes("@media (max-height: 500px)"), "CSS missing short-viewport unstick rule");
const tabletBlock = appCss.slice(appCss.indexOf("@media (max-width: 1024px)"));
assert.ok(tabletBlock.includes("#store-chips") && tabletBlock.includes("overflow-x: auto"),
  "tablet/mobile CSS should make #store-chips horizontally scrollable");
assert.ok(tabletBlock.includes("min-width: 0") && tabletBlock.includes("max-width: 100%"),
  "tablet/mobile #store-chips must constrain width to prevent page overflow");
const coarseBlock = appCss.slice(appCss.indexOf("@media (pointer: coarse)"));
assert.ok(coarseBlock.includes(".store-top-btn") && coarseBlock.includes(".store-feed-notice .btn-ghost"),
  "coarse pointer rule must include .store-top-btn and .store-feed-notice .btn-ghost");

// 5. JS wiring checks
assert.ok(/from "\/js\/store_feed\.js\?v=\d+"/.test(appJs), "app.js must import /js/store_feed.js");
assert.ok(appJs.includes("IntersectionObserver"), "app.js missing IntersectionObserver");
assert.ok(appJs.includes("relatedSearchSeq"), "app.js missing decoupled relatedSearchSeq");
assert.ok(appJs.includes("Math.floor(h)"), "syncStoreHeaderHeight must floor header height to prevent sub-pixel seam");
assert.ok(appJs.includes('chip.setAttribute("aria-pressed"'), "format chips must set aria-pressed");
assert.ok(appJs.includes('document.body.classList.toggle("view-store", view === "store")'),
  "app.js must toggle body.view-store class");
assert.ok(!appJs.includes("#store-pager") && !appJs.includes("#store-prev") && !appJs.includes("#store-next"),
  "app.js should not reference removed pager elements");
const resetMatch = appJs.match(/function resetStoreFeed[\s\S]*?\n\}/);
assert.ok(resetMatch && resetMatch[0].includes("clearTimeout(zlibTimer)"),
  "resetStoreFeed must cancel pending zlibTimer");
const loadRelatedMatch = appJs.match(/async function loadRelated\(r\) \{[\s\S]*?\n\}/);
assert.ok(loadRelatedMatch, "loadRelated function not found");
const loadRelatedCode = loadRelatedMatch[0].replace(/\/\/.*$/gm, "").replace(/\/\*[\s\S]*?\*\//g, "");
assert.ok(!loadRelatedCode.includes("zlibSearchSeq"),
  "loadRelated must not share zlibSearchSeq");

console.log("store scroll UI checks passed");
