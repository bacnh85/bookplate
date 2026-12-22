import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { nextSeriesNumber } from "../web/js/utils.js";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

const readerJs = read("web/reader.js");
const appJs = read("web/app.js");
const swJs = read("web/sw.js");
const appCss = read("web/app.css");
const indexHtml = read("web/index.html");
const readerHtml = read("web/reader.html");

// 1. Reader TTS, safe insets, popovers, search labels, TOC sync, localStorage guards
assert.ok(readerJs.includes("tts = view.tts;"), "ttsReinit must bind tts = view.tts");
assert.ok(readerJs.includes("ttsLastDoc") && readerJs.includes("gen !== ttsGen"), "TTS must stop at end of book and guard rapid toggles");
assert.ok(readerJs.includes('typeof speechSynthesis !== "undefined"'), "speechSynthesis must be guarded");
assert.ok(readerJs.includes("try { items = await annoApi"), "loadAnnotations must tolerate offline failure");
assert.ok(!readerJs.includes("function ttsSpeak"), "dead ttsSpeak should be removed");
assert.ok(readerJs.includes('side === "bottom" ? cs.paddingBottom : cs.paddingTop'), "probeSafeInset must read paddingBottom");
assert.ok(readerJs.includes("if (!bookRes.ok)"), "non-401 bookRes errors must call showOpenError");
assert.ok(readerJs.includes('try { return localStorage.getItem(k); } catch'), "localStorage reads must be wrapped");
assert.ok(readerJs.includes('e.target.closest("input, textarea, select, [contenteditable]")'), "Arrow keys must skip form inputs");
assert.ok(readerJs.includes('e.key === "Escape"'), "Escape must close reader popovers");
assert.ok(readerJs.includes("firstInSection"), "search must label first hit per section");
assert.ok(readerJs.includes("sel.value = tocItem.href") || readerJs.includes("if (!sel.hidden"), "relocate must sync TOC dropdown");

// 2. App status/rating, store queue paint, series state, refreshMe, Saved indicator, offline toggle, dialogs, localStorage
assert.ok(!appJs.includes("{ status: null, rating: null }"), "clearing status must not wipe rating");
assert.ok(appJs.includes("Number.isFinite(parsed)") && appJs.includes("Math.round(parsed * 2) !== parsed * 2"),
  "rateBook must validate 0.5-step ratings");
assert.ok(!appJs.includes('rowSource(r) === "libgen" ? null :'), "paintStoreRow must not skip LibGen jobs");
assert.ok(appJs.includes("refreshMe()"), "devices/settings changes should call refreshMe()");
assert.ok(appJs.includes('"Saved ✓"'), "settings save should give visual confirmation");
assert.ok(appJs.includes("Save for offline") && appJs.includes("Remove offline copy"), "bookMenuItems must expose offline toggle");
assert.ok(appJs.includes("cache.put(`/api/books/${b.id}`"), "toggleOfflineBook must cache book metadata for offline opening");
assert.ok(appJs.includes('dlg.returnValue = ""'), "dialogs must reset returnValue before showModal");
assert.ok(!/[^.\w]localStorage\.(get|set)Item/.test(appJs.replace(/try\s*\{[^}]*localStorage[^}]*\}\s*catch/g, "")),
  "all localStorage get/set calls in app.js must be guarded");

// 3. CSS & Service Worker & asset stamps
assert.ok(appCss.includes(".series-group .strip .tile { flex: 0 0 136px; }"), "series strip tiles need fixed width");
assert.ok(/const VERSION = "bookplate-v(?:5|6|7|8|9|\d{2,})";/.test(swJs), "sw cache version must be bumped past v4");
assert.ok(swJs.includes("catch {\n      const anyVersion = await caches.match(e.request, { ignoreSearch: true });"),
  "ignoreSearch fallback must only run in offline catch");
assert.ok(/\/app\.css\?v=\d+/.test(indexHtml) && /\/app\.js\?v=\d+/.test(indexHtml), "index.html stamps present");
assert.ok(/\/app\.css\?v=\d+/.test(readerHtml) && /\/reader\.js\?v=\d+/.test(readerHtml), "reader.html stamps present");

// 4. Find next in series
assert.equal(nextSeriesNumber([]), null);
assert.equal(nextSeriesNumber([{ series_index: null }]), null);
assert.equal(nextSeriesNumber([{ series_index: 1 }, { series_index: 2 }]), 3);
assert.equal(nextSeriesNumber([{ series_index: 1 }, { series_index: 3 }]), 2);
assert.equal(nextSeriesNumber([{ series_index: 2 }, { series_index: 3 }]), 1);
assert.equal(nextSeriesNumber([{ series_index: 1 }, { series_index: 1.5 }, { series_index: 2 }]), 3);
assert.equal(nextSeriesNumber([{ series_index: 0.5 }]), 1);
assert.equal(nextSeriesNumber([{ series_index: -2 }, { series_index: 0 }, { series_index: "abc" }, { series_index: Infinity }]), null);
assert.equal(nextSeriesNumber([{ series_index: 1e9 }]), 1);
assert.ok(appJs.includes("series-find-btn") && appJs.includes("Find #${nextNum}"), "Find next in series button wired");
assert.ok(appJs.includes('show("wishlist")') && appJs.includes('$("#wl-title").value'), "Wishlist prefill fallback wired");
assert.ok(appCss.includes(".series-hdr"), "series-hdr CSS present");

console.log("phase2 UI checks passed");
