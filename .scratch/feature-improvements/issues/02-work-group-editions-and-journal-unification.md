# 02: Work Group Journal Sync, Editions & Reading Journal Unification

**What to build:** Synchronize **Reading Status** and **Reading Journal** across linked **Editions** of a **Work Group** (per ADR 0002), fix format filtering and **Series**/**Author Hub** deduplication for grouped works, unify editable **Read Entries** into Yearly **Reading Goals**, and fix Calibre synopsis import and `"Last, First"` author parsing.

**Blocked by:** 01

**Status:** resolved

- [x] Implement **Work Group** journal/status fan-out on write and merge on link (`app/reading_activity.py`, `app/library.py`, `docs/adr/0002-work-group-journal-sync-and-per-file-progress.md`): merge non-empty fields, take highest **Reading Status**, and union **Personal Tags** and **Read Entries** across sibling **Editions** while keeping **Reading Progress** and **Annotations** per file.
- [x] Fix `Group editions` format filtering (`app/services.py:collapse_work_groups`, `web/app.js:loadShelf`) so a grouped **Work Group** matches any format contained in its linked **Editions** (e.g., an EPUB+PDF group appears under `PDFs` as well as `Books`).
- [x] Deduplicate **Work Groups** consistently across **Series** (`app/library.py:list_series`) and **Author Hub** (`app/library.py:get_author_hub`), normalize ratings consistently via `services.normalize_rating`, and use `shares.created_at`/`collection_shares.created_at` fallback when computing `added_days` for shared books.
- [x] Replace the unsearchable `#sd-group-btn` `<select>` (`web/app.js:2470-2488`) with a searchable **Edition** linking picker showing title, author, year, format, and size; turn upload `similar` book hints (`web/app.js:910`) into inline actions (**Link as edition**, **Replace**, **Dismiss**).
- [x] Add `PATCH /api/books/{id}/reads/{log_id}` and UI editing for **Read Entries** (`app/reading_activity.py`, `app/routers/journal.py`, `web/index.html`, `web/app.js`); synchronize the single **Reading Journal** summary fields (`status`, `started_at`, `finished_at`, `reread_count`) with **Read Entries**.
- [x] Update `_finished_this_year` (`app/reading_activity.py:795-808`) so re-reads logged as **Read Entries** in the current year count toward `finished_year` and yearly **Reading Goals**.
- [x] Route Calibre `comments` into `books.description` instead of `user_book_meta.review` (`app/routers/journal.py:598-605`), and populate `year`/`languages` when present; fix StoryGraph `reread_count` parsing (`app/routers/journal.py:486`).
- [x] Fix `library._split_authors` (`app/library.py:303-304`) so `"Last, First"` author names (e.g., `"Tolkien, J.R.R."`) are not split into two separate authors.
- [x] Update `shelf_matcher` importers so matched **Work Groups** propagate journal imports cleanly via fan-out, and add/update tests across `scripts/test_series.py`, `scripts/test_reading_activity.py`, `scripts/test_journal_import.py`, and `scripts/test_library_domain.py`.

## Comments

- Resolved on `feat/feature-improvements` (impl `786619e`, merge `d99e7cb`, review fixes `0c4560f`; review fixes merged in `f9eea98`).
