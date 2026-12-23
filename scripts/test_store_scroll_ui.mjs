import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

const indexHtml = read("web/index.html");
const appCss = read("web/app.css");
const appJs = read("web/app.js");

// 1. Markup: sticky bar, status, footer, sentinel, back-to-top present; old pager removed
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

// 2. CSS rules for sticky header, tablet/mobile scrollable chips, skeletons, animation, back-to-top, touch targets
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

// 3. Top-level app shell wiring checks (behavioral state-machine logic is tested in test_book_store.mjs)
assert.ok(appJs.includes('from "/js/book_store.js"'), "app.js must import /js/book_store.js");
assert.ok(!appJs.includes("/js/store_feed.js"), "app.js must not import deleted /js/store_feed.js");
assert.ok(appJs.includes("IntersectionObserver"), "app.js missing IntersectionObserver");
assert.ok(appJs.includes("Math.floor(h)"), "syncStoreHeaderHeight must floor header height to prevent sub-pixel seam");
assert.ok(appJs.includes('chip.setAttribute("aria-pressed"'), "format chips must set aria-pressed");
assert.ok(appJs.includes('document.body.classList.toggle("view-store", view === "store")'),
  "app.js must toggle body.view-store class");
assert.ok(!appJs.includes("#store-pager") && !appJs.includes("#store-prev") && !appJs.includes("#store-next"),
  "app.js should not reference removed pager elements");

console.log("store scroll UI checks passed");
