# 06: Offline Reading Precaching & IndexedDB Sync Outbox

**What to build:** Ensure `Save for offline` precaches all required format modules, fonts, and **Book Club** annotations, surface offline badges/filters on the **Shelf**, and add an IndexedDB offline outbox so offline **Reading Progress**, **Reading Sessions**, **Annotations**, and bookmarks sync reliably without silent loss.

**Blocked by:** 04, 05

**Status:** resolved

- [x] Extend `web/js/offline_book_cache.js:51-77` and `web/sw.js` (via dynamic asset rendering in `app/assets.py`) to precache `/foliate-js/*` format modules (`view.js`, `epub.js`, `pdf.js`, `comic-book.js`, `mobi.js`, `fb2.js`, `vendor/pdfjs/*`, `vendor/zip.js`) and Vietnamese Literata font subsets (`Literata-VF-viet.woff2`, `Literata-Italic-VF-viet.woff2`) so saved formats open offline even if never opened online first.
- [x] Fix **Book Club** offline annotation caching: cache `/api/books/{id}/annotations?include_shared=1` alongside base annotations (or match with `ignoreSearch` where appropriate in `web/sw.js:146`) so **Annotations** never vanish offline when **Book Club** is enabled.
- [x] Add a visible offline indicator badge on cached book tiles (`web/app.js:229-294`) and an `"Offline"` filter option on the **Shelf**.
- [x] Implement a lightweight IndexedDB offline outbox (`web/js/offline_book_cache.js`, `web/js/reader_progress.js`, `web/reader.js`):
  - Generate client-side idempotency IDs for offline-created **Annotations** and bookmarks (`app/notebook.py`, `app/db.py`) so retries never create duplicates.
  - Apply last-write-wins by client timestamp for offline edits and deletes.
  - Apply newest-timestamp wins for **Reading Progress** while always recording offline **Reading Session** elapsed active minutes so offline reading time is never lost.
- [x] Replace silent `.catch(() => null)` handlers in `web/reader.js:583-588,763-781` with explicit `"Saved offline — will sync"` status feedback, and drain the outbox automatically on reconnect (`online` event / reader & app boot).
- [x] Add/update tests in `scripts/test_offline_book_cache.mjs`, `scripts/test_reader_progress.mjs`, `scripts/test_sw_allowlist.mjs`, and `scripts/test_notebook_domain.py`.

## Comments

- Resolved on `feat/feature-improvements` (impl `3070fa7`, merge `ee7ea03`, review fixes `0c4560f`; review fixes merged in `f9eea98`).
