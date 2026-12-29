# 01: Shelf Owner Editing, Reversible Trash & Lossless Replace

**What to build:** Grant shared catalog editing to any active **Shelf Owner** (per ADR 0001), make **Trash** truly reversible across **Collections**/shares/**Vocabulary**/Bulk Remove, demote purged sole-owned book **Annotations** to **External Clippings**, make Replace File lossless, and tighten direct-share validation and recipient controls.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Update `app/services.py:editable_book` (and check `app/ingestion.py` dedup flow) so any active **Shelf Owner** (holding `user_books`) plus admins may edit shared `books` metadata, covers, **Metadata Locks**, and **Work Group** links (see `docs/adr/0001-shared-catalog-editable-by-any-shelf-owner.md`).
- [x] Preserve `collection_books` memberships when moving a book to **Trash** (`app/services.py:soft_or_hard_remove_book`, `app/library.py:restore_from_trash`) while hiding trashed books from **Collection** listings, direct shares, and **Vocabulary** jump links; restoring returns the book to its prior **Collections**.
- [x] Change `POST /api/books/bulk` `action="delete"` (`app/main.py:bulk_books`) to soft-delete to **Trash** (`trash=True`) by default, and align menu/bulk labels so permanent deletion only happens from **Trash** (`Delete forever`).
- [x] Add a **Trash** item count badge on `#nav-trash` plus search and **Restore all** inside the **Trash** dialog (`web/index.html`, `web/app.js`).
- [x] Change `annotations.book_id` purge semantics (`app/db.py`, `app/services.py`) so permanently purging a sole-owned book demotes its **Annotations** to **External Clippings** (`book_id=NULL`, preserving `source_title`) instead of cascading deletion; update re-uploading a trashed file to surface `"Restored from Trash"` instead of `"Already on shelf ✓"`.
- [x] Make Replace File (`app/ingestion.py:migrate_and_trash_replaced_book`) migrate `reading_progress`, `reading_sessions`, `work_group_id`, `shares`, `public_links`, and user-curated/locked `books` metadata + custom cover alongside existing migrated tables; add a concise confirmation summary in the Replace UI (`web/index.html`, `web/app.js`).
- [x] Validate self-share and pending/disabled recipients in `sharing.share_book` (`app/sharing.py:38-53`) to match `share_collection`.
- [x] Add single-book `"Remove shared book"` for direct-share recipients (`b.own == 0` in `web/app.js:bookMenuItems`) and allow recipients to leave/hide a shared **Collection** (`app/sharing.py`, `web/app.js`).
- [x] Add/update behavioral tests covering deduped **Shelf Owner** editing (including after original **Uploader** purges), reversible **Trash** + **Collection** restore, Bulk Remove soft-delete, purge demotion to **External Clippings**, lossless Replace File, and share validation/leave flows.

## Comments

- Resolved on `feat/feature-improvements` (impl `e521dab`, merge `8669ef9`, review fixes `0c4560f`; review fixes merged in `f9eea98`).
