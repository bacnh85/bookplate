# 08: Book Store, Account Pool, Wishlist Loop & Per-Source Download Workers

**What to build:** Split the **Download Queue** into independent per-source household workers with per-user round-robin scheduling on Z-Library (per ADR 0003), fix stale re-queueing and `shelf_matcher` detection, close the **Wishlist** ↔ **Book Store** loop, make Store source tabs dynamic, complete **Account Pool** management UI, and upgrade **Download Queue** UX.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Replace the single global FIFO download worker (`app/main.py:1875-1889,2002`) with independent per-source household workers (`docs/adr/0003-per-source-household-download-workers.md`); use per-user round-robin job claiming on quota-limited **Book Sources** (Z-Library **Account Pool**) so no single user starves the household.
- [x] Migrate `download_jobs` uniqueness to `(user_id, source, zlib_id)` (`app/db.py:86`) and reset stale `done` rows back to `queued` when a user re-queues a previously downloaded-then-deleted book (`app/download_queue.py:81-102`); render `in_library === 0` accurately in `web/app.js:jobStatusLine`.
- [x] Wire `app/shelf_matcher.py` into `_mark_shelf_rows` (`app/main.py:1087-1128`) so uploads and cross-source editions show as owned, and make `"On shelf ✓"` clickable to open the shelf book (`web/app.js:paintStoreRow,openDetail`).
- [x] Close the **Wishlist** ↔ **Book Store** loop: add **Add to Wishlist** on Store rows and detail modal (`web/app.js`), add `PATCH /api/wishlist/{id}` + `series`/`series_index` inputs in `#wl-form` (`web/index.html:278-284`), auto-fulfill/remove matching **Wishlist** entries on upload or completed download, and fix Series `Find #N` (`web/app.js:689-706`, `web/js/utils.js:24-39`) to handle decimal novellas and preserve author name.
- [x] Drive Store source tabs dynamically from `/api/sources` (`web/js/book_store.js`, `web/index.html`), expose sorting and all 14 `_LANG_ALIASES` languages, show active healthy LibGen **Mirror** (`status_summary()`) and promote fastest healthy mirror after `test_mirrors` (`app/sources/libgen.py:967-1005`), pass `prefer_full=True` for Store detail covers where available, and preserve zero-quota LibGen alternatives in federated dedup (`app/sources/__init__.py:287-311`).
- [x] Fix `loadRelated` / `renderRelated` (`web/js/book_store.js:419-448`, `web/app.js:3135-3176`) to respect active filters and show `"On shelf ✓"` badges, and fix stale setup hints pointing to `Admin → Settings` instead of `Settings → Z-Library`.
- [x] Complete Z-Library **Account Pool** UI (`web/app.js:4716-4852`): add edit & priority/reorder controls (`PATCH /api/admin/zlib/accounts/{id}`), add an account picker in Admin → Z-Library and show pool-wide quota (`/api/zlib/limits`) in the header, hydrate `_quota` from `zlib_usage` on startup so restarts never show `0 of 0`, show `reset_at` in `formatQuota` (`web/js/download_queue.js:32-39`), rotate/fail over across pool accounts on `SourceUnavailable` during search (`app/sources/zlibrary.py:1116-1145`), scope `_eapi_winners` per account/domain with TTL on failure, and remove the dead Booklists UI placeholder.
- [x] Upgrade **Download Queue** UX (`web/js/download_queue.js`, `web/app.js`, `app/download_queue.py`): support cancelling in-flight jobs, show completion toasts + refresh active **Shelf**/Home view + `"Open"` button on completed rows, display `attempts` and `next_attempt_at` retry/backoff info, add bulk **Clear completed**, **Clear failed**, and **Retry all failed**, and remove dead `"canceled"` UI drift or wire it consistently.
- [x] Add/update tests in `scripts/test_book_source_seam.py`, `scripts/test_queue_and_kindle_domain.py`, `scripts/test_book_store.mjs`, `scripts/test_download_queue.mjs`, `scripts/test_libgen.py`, and `scripts/test_zlibrary.py`.

## Comments

- Resolved on `feat/feature-improvements` (impl `1c8a0ea`, merge `82de24e`, review fixes `0c4560f`; review fixes merged in `f9eea98`).
