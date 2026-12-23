# 02: Extract shared Quote Card module with CJK wrapping for reader and Notebook

**What to build:** A single shared 1080x1080 canvas Quote Card module combining CJK/Thai/unbroken-token character-level line wrapping with Bookplate's warm paper and oxblood card design, used by both the ebook reader and Notebook.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Shared Quote Card module handles multi-paragraph wrapping, character-level fallback for CJK/Thai and long unbroken tokens, font-size fitting, and ellipsis truncation
- [x] Both the ebook reader and Notebook use the shared Quote Card module, deleting both duplicated canvas implementations
- [x] Behavioral Node tests verify ASCII, CJK, unbroken-token, and truncation line wrapping plus card rendering against a minimal canvas context stub
- [x] CI syntax checks include the new module, and all test suites pass

## Comments

- Implemented in `2b03f47` (`web/js/quote_card.js`, `scripts/test_quote_card.mjs`, wired into `web/reader.js` and `web/js/notebook.js`), merged into `feat/deepen-reader-and-quote-card` at `87f7c57`.
- Code-review fix pass (`75deecf`, merged at `941a155`) guarded empty `shown` in `fitQuoteLines` when `maxHeight <= 0` and deduplicated word-split handling via `startLineWithWord`.
