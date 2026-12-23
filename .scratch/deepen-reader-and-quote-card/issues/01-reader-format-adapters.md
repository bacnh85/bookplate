# 01: Build Reader Format adapter seam (Reflow vs. PDF) and re-home orphaned PDF helpers

**What to build:** A Reader Format module providing Reflow/Overlayer and PDF/textLayer adapters behind one uniform interface for highlights, selection-to-locator capture, annotation navigation, redrawing, and search, re-absorbing the five orphaned PDF helpers out of the shared utilities module.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Reader Format module defines a clean interface implemented by both a Reflow/Overlayer adapter and a PDF/textLayer adapter (with image-only fixed-layout books handled safely)
- [x] All five PDF helper functions (locator parsing, highlight classes, search regex, text offset capture, and span wrapping) move into the PDF adapter and are removed from the shared utilities module
- [x] Behavioral Node tests exercise both adapters through the Reader Format interface, replacing imports against the removed utility exports
- [x] CI syntax checks include the new module, and existing test suites pass

## Comments

- Implemented in `2debba7` (`web/js/reader_format.js`, `scripts/test_reader_format.mjs`, removed orphaned PDF helpers from `web/js/utils.js`), synced in `c90c651`, merged into `feat/deepen-reader-and-quote-card` at `f38651d`.
- Code-review fix pass (`75deecf`, merged at `941a155`) separated `view.init` from `jumpToAnnotation` in PDF `openAtDeepLink`, added `resolveNavigation` fallback for non-`pdf:p...` PDF deep links (e.g. bookmarks), exported `createNoopFormat`, and deduplicated Reflow highlight iteration via `forEachHighlight`.
