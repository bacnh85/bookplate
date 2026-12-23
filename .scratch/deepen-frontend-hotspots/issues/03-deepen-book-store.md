# 03: Deepen Book Store module, absorb shallow feed helper, and replace regex scroll tests

**What to build:** A headless **Book Store** module owning search debouncing, infinite-scroll pagination, cross-source deduplication, empty-page skip pausing, partial-source warnings and retry, persisted filters, decoupled related-author search, and session reset — deleting the shallow standalone feed helper and replacing internal-variable regex tests with interface-level behavioral tests.

**Blocked by:** 01: Introduce shared Client Transport module and wire it into the main app, 02: Extract headless Download Queue module and wire downloads dialog & Book Store

**Status:** resolved

- [x] **Book Store** module absorbs all deduplication, status formatting, format validation, and partial-error formatting logic and deletes the standalone shallow feed helper module
- [x] Search input debouncing, superseded-search sequence cancellation, infinite-scroll pagination, three-page empty-skip pause/resume, and partial-source same-page retry work identically to before
- [x] Related-author search runs under an independent sequence guard so opening book details never cancels or corrupts main feed pagination
- [x] Source, format, and language filters persist via injected storage and clear via the module's session-reset hook on logout
- [x] Behavioral Node tests exercise the **Book Store** interface directly with in-memory transport, storage, clock, and **Download Queue** adapters
- [x] Internal-variable regex assertions on the main app shell are removed while genuine HTML, accessibility, and CSS structural checks remain green
- [x] CI syntax checks and offline precache drop the deleted helper and include the new **Book Store** module, and all test suites pass

## Comments

- Implemented in `447b5d2` (`web/js/book_store.js`, deleted `web/js/store_feed.js`, `scripts/test_book_store.mjs`, updated `scripts/test_store_scroll_ui.mjs`), merged with Ticket 04 in `750e803`, and merged into `feat/deepen-frontend-hotspots` at `dd2f4f8`.
- Code-review fix pass (`bf75e59`, merged at `39fd616`) fixed stale `#zlib-error` partial warning on page-1 `retryPage()` failure, moved `renderedRelatedKey` assignment after the `detailBook` mismatch guard, extracted `appStorage` and `renderNotice`, and added a regression test in `scripts/test_book_store.mjs`.
