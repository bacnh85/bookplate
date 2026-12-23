# 04: Rewire reader onto Format adapters, Reader Progress, and shared Client Transport

**What to build:** Simplify the ebook reader bootstrap so all format-specific annotation/search branches delegate to the Reader Format adapter, progress sync delegates to Reader Progress, and all reader HTTP requests flow through the shared Client Transport with consistent unauthorized cache-wipe and redirect handling.

**Blocked by:** 01: Build Reader Format adapter seam (Reflow vs. PDF) and re-home orphaned PDF helpers, 02: Extract shared Quote Card module with CJK wrapping for reader and Notebook, 03: Build headless Reader Progress module and shared Offline Book Cache helpers

**Status:** resolved

- [x] Reader script delegates highlight drawing, removal, redraw, selection capture, jump, and search to the Reader Format adapter, removing scattered PDF format conditionals
- [x] Reader script delegates debounced progress sync, clock-offset anchoring, newer-of resume, and deep-link suppression to the Reader Progress module
- [x] All reader HTTP calls (book metadata, annotations, progress, vocabulary, dictionary, translation, AI passage, TTS, fonts) flow through the shared Client Transport with consistent 401 offline-cache wipe and redirect
- [x] Duplicated localStorage helper declarations are removed from the reader script in favor of the shared utilities module, while iOS safe-area and chrome auto-hide stay simple in the bootstrap
- [x] Obsolete internal-variable grep assertions on the reader script are replaced by behavioral module tests, and all backend, frontend, and CI checks pass

## Comments

- Implemented in `2ea6c4f` (`web/js/client_transport.js`, `scripts/test_client_transport.mjs`, `web/reader.js`, `scripts/test_frontend.py`, `scripts/test_phase2_ui.mjs`, `scripts/test_notebook_ui.mjs`, `scripts/test_reader_tools_ui.mjs`), merged into `feat/deepen-reader-and-quote-card` at `de9e895`.
- Code-review fix pass (`75deecf`, merged at `941a155`) reused `createNoopFormat` in `web/reader.js` and removed obsolete internal-variable/syntax grep assertions from `scripts/test_notebook_ui.mjs`, `scripts/test_phase2_ui.mjs`, and `scripts/test_reader_tools_ui.mjs`.
