# 03: Personal Tags, Scoped Search, Smart Shelves, Bulk Ops & Metadata Locking

**What to build:** Make **Personal Tags** first-class and searchable, scope `#search` to the active view, fix **Smart Shelf** rule correctness and preview/sorting UX, expand Bulk Select across views, and unify metadata re-fetching, matching, **Metadata Locks**, and EPUB write-back.

**Blocked by:** 02

**Status:** resolved

- [x] Wire `GET /api/tags` into the UI (`web/index.html`, `web/app.js`) for **Personal Tag** autocomplete in the **Reading Journal** and clickable tag filter chips in the shelf view, clearly labeled separately from catalog **Categories** and **Notebook Tags**.
- [x] Index personal tags and reviews (plus language/year/format) for search (`app/db.py`, `app/library.py`) so searching by a **Personal Tag** returns matching books.
- [x] Scope `#search` (`web/app.js:818-824`) to the active **Collection**, **Smart Shelf**, **Wishlist**, or **Trash** by default, with a one-click *"Search entire shelf"* toggle/button when results are filtered.
- [x] Make **Series**, **Categories**, **Language**, and **Personal Tags** clickable filter links inside Book Detail (`web/app.js:2338-2358`), and surface **Series** and **Author Hubs** in sidebar navigation so they are reachable from any view.
- [x] Fix **Smart Shelf** rules (`app/collections.py:303-396`): do not treat `NULL` rating as `0` on `<=`/`<` comparisons, add exact tag matching plus `not_contains`/`is_empty`, add format pickers for `ext`, and add missing fields (`title`, `ownership`, `in_collection`, `has_highlights`, `reread_count`, `started_at`/`finished_at`).
- [x] Render `res.books` live matches in the **Smart Shelf** preview (`web/app.js:1994-2009`), allow temporary sort override on **Smart Shelves** (`web/app.js:1417-1418`), and avoid running full shelf queries in `list_smart_shelves` unless counts are displayed.
- [x] Enable Bulk Select inside **Collections**, **Smart Shelves**, and **Author Hubs** (`web/app.js:235`), and expand `POST /api/books/bulk` (`app/main.py:884-936`) with **Remove from collection**, **Add/remove Personal Tag**, **Re-fetch metadata**, and **Link as editions** (alongside **Move to Trash** from ticket 01).
- [x] Align `metadata.enrich` (`app/metadata.py:710-722`) with `search_candidates` so **Hardcover** is queried when configured, and send full `authors + title` (not title-only) when clicking **Re-fetch metadata** (`web/app.js:2543`).
- [x] Show current vs. candidate field values side-by-side in `#meta-match-dialog` (`web/app.js:2590-2645`), add an explicit ISBN input (wiring existing `?isbn=`), and auto-lock manually edited fields in `#sd-form` by default with clear per-field unlock toggles.
- [x] Update `app/epub_tools.py:embed_metadata_in_epub` to write `<dc:date>` (`year`) and clear OPF fields emptied in Bookplate.
- [x] Add/update unit and UI tests in `scripts/test_smart_shelves.py`, `scripts/test_smart_shelves_ui.mjs`, `scripts/test_metadata_tools.py`, `scripts/test_metadata_tools_ui.mjs`, and `scripts/test_library_domain.py`.

## Comments

- Resolved on `feat/feature-improvements` (impl `0c44816`, merge `8ad4696`, review fixes `0c4560f`; review fixes merged in `f9eea98`).
