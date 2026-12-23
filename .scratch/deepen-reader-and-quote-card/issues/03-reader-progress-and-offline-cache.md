# 03: Build headless Reader Progress module and shared Offline Book Cache helpers

**What to build:** A headless Reader Progress synchronization/resume module and a shared Offline Book Cache module (fixing the bug where saving a PDF for offline reading skipped caching its annotations), wired into the main app's offline toggle and tested in Node.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Headless Reader Progress module owns debounced progress PUTs, transient error retries, server clock-offset anchoring, skew-proof newer-of resume comparison, and deep-link progress-save suppression over injected transport, storage, and clock adapters
- [x] Shared Offline Book Cache module centralizes the offline API cache name and save, clear, and list helpers, caching annotations for PDF books just like reflowable books
- [x] Main app shell uses the shared Offline Book Cache module instead of duplicating cache-name strings and skipping PDF annotations
- [x] Behavioral Node tests verify Reader Progress sync/retry/resume/suppression and Offline Book Cache PDF annotation caching using in-memory adapters
- [x] CI syntax checks include the new modules, and all test suites pass

## Comments

- Implemented in `56eaa80` (`web/js/reader_progress.js`, `web/js/offline_book_cache.js`, `scripts/test_reader_progress.mjs`, `scripts/test_offline_book_cache.mjs`, wired into `web/app.js`), merged into `feat/deepen-reader-and-quote-card` at `acfa410`.
- Code-review fix pass (`75deecf`, merged at `941a155`) added in-flight `flush()` deduplication and stale-error guards (`pendingPos === pos`) in `reader_progress.js`, plus partial-write rollback in `saveBook()` and per-key URL parsing in `listBookIds()` in `offline_book_cache.js`.
