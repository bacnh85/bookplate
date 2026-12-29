# Bookplate Feature Quality, Coherence & Domain Alignment

**Status:** resolved

## Problem Statement

A full-app product audit across Bookplate's four pillars—Catalog/Metadata, Reader/Notebook/Reading Activity, Book Store/Queue/AI Assistant, and Device Sync/Auth/Admin/MCP—uncovered recurring coherence gaps, half-wired UI flows, cross-feature edge cases, and terminology drift against `GLOSSARY.md`:

- **Catalog & Ownership:** Content-addressed deduplication splits `own` (`user_books`) from `added_by` (`books`), locking sole remaining **Shelf Owners** out of editing; `Group editions` breaks format filtering and hides per-file status/ratings; **Trash** permanently prunes **Collections** and Bulk Remove bypasses **Trash**; **Replace File** drops progress, sessions, edition links, shares, **Public Links**, and locked metadata; **Personal Tags** are orphaned in the UI; **Public Links** allow re-sharing non-owned books via a **Collection** and stay live for disabled users.
- **Reader, Notebook & Reading Activity:** Reflowable TTS sentence highlighting and mid-chapter page turning are broken; Neural TTS stalls between sentences; offline reading misses `/foliate-js/*` format modules, Vietnamese fonts, and **Book Club** `?include_shared=1` caches, and silently drops offline highlights/bookmarks; CBZ displays broken bookmark UI; non-ASCII vocab capture is blocked; **Reading Sessions** miss long books and use server UTC; Yearly **Reading Goals** ignore **Read Entries**; **Daily Review** lacks undo, keyboard shortcuts, and an unarchive view; **Vocabulary** ignores book visibility; exports drop fields inconsistently.
- **Book Store, Queue & AI Assistant:** Re-queueing a deleted book hits a stale `done` row; one global FIFO worker lets LibGen block Z-Library; federated search drops zero-quota LibGen alternatives; Store "On shelf" ignores uploads/editions; **Wishlist** is disconnected from **Book Store**; **Account Pool** lacks edit/reorder and multi-account admin UI; **AI Assistant** has only 2 tools, truncates shelf context at 200 books without status/progress/ratings/tags/wishlist, drops `series` in `update_meta`, emits no streaming tool progress, and loses **Action Cards** on reload.
- **Device Sync, Auth, Admin & MCP:** Stock **KOReader Sync** fails out of the box (full MD5 vs. partial MD5, raw `bp_` vs. MD5 `x-auth-key`, one-way only, zero UI/docs); **Kobo Sync** is unpaginated, drops `SpentReadingMinutes`, skips metadata updates, leaves archived books stuck, and can wipe a device if a scoped shelf is deleted; **OPDS Catalog** blocks password users from using **API Tokens**; **Single Sign-On** `auto_link="email"` checks `username` instead of `email`; **Broadcast** lacks recipient selection and Kindle opt-out; **Watch Folder** lacks `ingest.user_id` UI and hides `_failed/` errors; MCP skips **Hardcover Scrobbling** and has tool/parameter parity gaps; `web/docs.html` is heavily stale.

## Solution

Deliver a cohesive **Tier 1** quality, correctness, and domain-alignment pass across 12 ordered, independently testable tickets (`issues/01`–`12`), anchored by updated domain terminology in `GLOSSARY.md` and three ADRs under `docs/adr/`. Defer larger net-new enhancements explicitly to the **Tier 2 Backlog** below.

## Domain Model & ADRs

- Canonical vocabulary: [GLOSSARY.md](../../GLOSSARY.md)
- [ADR 0001: Shared catalog records are editable by any active Shelf Owner](../../docs/adr/0001-shared-catalog-editable-by-any-shelf-owner.md)
- [ADR 0002: Synchronize Reading Journal across a Work Group while keeping progress per file](../../docs/adr/0002-work-group-journal-sync-and-per-file-progress.md)
- [ADR 0003: Execute the Download Queue with independent per-source household workers](../../docs/adr/0003-per-source-household-download-workers.md)

## Tier 1 Implementation Decisions

### Pillar 1 — Catalog, Organization, Sharing & Metadata
- Any active **Shelf Owner** (plus admins) may edit a book's shared catalog record, cover, **Metadata Locks**, and **Work Group** links (ADR 0001).
- **Trash** is fully reversible: preserve **Collection** memberships while trashed, hide direct shares and **Vocabulary** jump links while trashed, default Bulk Remove to soft-delete to **Trash**, and demote **Annotations** of purged sole-owned books to **External Clippings** rather than cascading deletes.
- **Replace File** is lossless: migrate `reading_progress`, `reading_sessions`, `work_group_id`, `shares`, `public_links`, and user-curated/locked metadata + custom cover alongside existing migrated tables.
- **Work Group** syncs **Reading Status** and **Reading Journal** (rating, review, **Personal Tags**, **Read Entries**) across linked **Editions** via write-time fan-out and link-time merge while keeping **Reading Progress** and **Annotations** per file (ADR 0002). Fix format filtering over grouped works, deduplicate **Series** and **Author Hub** counts, and add a searchable edition-linking picker plus inline upload similarity actions.
- Split **Reading Status** (`want`/`reading`/`read`/`dnf`) from **Reading Journal**, unify editable **Read Entries** so re-reads feed Yearly **Reading Goals** and `reread_count`, route Calibre `comments` into `books.description` instead of personal `review`, and fix `"Last, First"` author splitting.
- Elevate **Personal Tags** (autocomplete from `GET /api/tags`, filter chips, FTS5 indexing), scope `#search` to the active view with a one-click *"Search entire shelf"* escape, fix **Smart Shelf** rule correctness (`rating` null handling, exact tag matching, `not_contains`/`is_empty`, live preview books, sort override), broaden Bulk Select across **Collections**, **Smart Shelves**, and **Author Hubs**, and align metadata enrichment/matching (Hardcover + full title/author on re-fetch, side-by-side current vs. candidate + ISBN input, auto-lock manual edits, EPUB `year`/cleared-field write-back).
- Keep **Public Links** download-only, close the non-owner **Collection** re-share bypass, invalidate links when their creator is disabled, and add a central *"My Public Links"* management view. Codify **Book Club** as household-wide opt-in highlight sharing per book, add **Book Club** filters, fix duplicate-CFI collisions, and allow shared-book recipients to export Obsidian notes from Book Detail.

### Pillar 2 — Reader, Notebook & Reading Activity
- Fix reflowable TTS sentence highlighting, start-from-current-position (`tts.from`), and mid-chapter page turns; add Neural TTS 1–2 sentence lookahead prefetch and relaxed/chunked rate limits; enable PDF TTS via `pdf.js:getPageText` and PDF Pages/Scroll toggle.
- Support working page-index bookmarks on CBZ while hiding text-highlight controls; allow saving any selected text (including accented/Vietnamese/CJK/unmatched terms) directly to **Vocabulary**.
- Precache `/foliate-js/*` format modules, Vietnamese Literata font subsets, and **Book Club** `?include_shared=1` annotation caches; add shelf offline badges and an offline filter; add a lightweight IndexedDB offline outbox using client-generated idempotency IDs for creates, last-write-wins timestamps for edits/deletes, and newest-timestamp position sync that always preserves offline reading session elapsed minutes.
- Move **Reading Sessions** additively to explicit active reading duration (idle-capped web reader heartbeats + Kobo `SpentReadingMinutes`) keeping `%`-delta estimation as fallback; add per-user timezone for streaks, daily/yearly goals, and stats; fix Home *"Continue Reading"* (include `reading` at 0%, exclude `dnf`/`read`).
- Polish **Daily Review** (keyboard shortcuts, intraday `"Again"` re-queue, Undo, Unarchive filter), enforce visibility & `include_external` on **Vocabulary**, add book filter + JSON export + unlinked Kobo vocab banner, and unify annotation/**Notebook** exporters (consistent YAML frontmatter, annotation tags, Readwise v2 `{"highlights": [...]}` schema).

### Pillar 3 — Book Store, Account Pool, Download Queue & AI Assistant
- Split execution into independent per-source household workers with per-user round-robin claiming on quota-limited **Book Sources** (ADR 0003); fix `UNIQUE(user_id, source, zlib_id)` and stale `done` re-queue after deletion.
- Wire `app/shelf_matcher.py` into Store *"On shelf ✓"* detection and make matched badges open the shelf book; close the **Wishlist** ↔ **Book Store** loop (Add to **Wishlist** on Store rows/detail, auto-fulfill on download/upload, `PATCH /api/wishlist/{id}`).
- Drive Store source tabs dynamically from `/api/sources`, add sorting and the full 14-language list, and keep zero-quota LibGen alternatives accessible in federated dedup.
- Complete **Account Pool** UI (edit/reorder accounts, account picker & pool-wide quota in Admin Z-Library, hydrate quota from `zlib_usage` on startup, display `reset_at`, mirror failover on search, remove dead Booklists UI).
- Upgrade **Download Queue** UX (cancel in-flight jobs, completion toast + active view refresh + Open button, retry attempts/`next_attempt_at` display, bulk Clear/Retry).
- Upgrade **AI Assistant**: add `search_library`, enrich shelf context with **Reading Status**, progress, ratings, **Personal Tags**, **Wishlist**, and **Reading Goals**; wire `ext`/`lang`/`all` and quota-aware fallback into `search_store`; expand **Action Cards** (`series`/`series_index`, journal/status/rating/tags, `wishlist_add`, `collection_remove`, *"Apply all"*, source & shelf badges); emit streaming tool-call status events; persist **Action Cards** in local history; add Retry on error and Admin *"Test AI"* button.

### Pillar 4 — Device Sync, Auth, Admin, Hardcover & MCP
- Make stock **KOReader Sync** work out of the box: compute and backfill KOReader partial MD5, add a dedicated per-user **KOReader Sync** Password/Key under Settings → **Devices & Sync** (stored as its `kosync` MD5 hash, handling `POST /users/create` while keeping `bp_` token compatibility), and add bidirectional Bookplate ↔ KOReader progress sync.
- Harden **Kobo Sync**: chunked `x-kobo-sync: continue` pagination, `ChangedEntitlement` on metadata/cover edits, un-archive UI/API, `Statistics.SpentReadingMinutes` + multi-state PUT support, and guard against wiping the device when a scoped shelf is deleted/unshared.
- Polish **Send to Kindle** (expose `kindle.from` to non-admins, Admin SMTP Test button, default Kindle device) and **OPDS Catalog** (allow `bp_` **API Tokens** for password users too, dynamic `<updated>` timestamps, sub-feed pagination, multi-author split, OPDS 2.0 navigation including **Smart Shelves**).
- Fix **Single Sign-On** `auto_link="email"` to match `users.email` (with fallback to `username`); clarify `logout-all` and add an optional checkbox to also revoke **API Tokens** and **Kobo Sync** tokens; add token `last_used_at`, optional expiry, and **Audit Log** entries.
- Upgrade **Broadcast** (unified naming, recipient selector, per-user Kindle broadcast opt-out, retry failed, **Trash**/visibility guard), move **Watch Folder** into its own Admin Settings section (`ingest.user_id` picker, recursive scan, `_failed/` error log + retry + *"Scan now"*), split Admin Settings into clean sections, rename *"Kindle devices"* tab to **Devices & Sync**, add System Diagnostics (disk breakdown, worker health, DB-only backup warning), and extend GC to cover `tmp/` and `_failed/`.
- Wire **Hardcover Scrobbling** in MCP `update_book_journal` and `update_reading_progress`, close MCP tool/parameter parity gaps, harden one-way **Hardcover Scrobbling** (surface errors, strict ISBN/title+author matching, Test buttons, sync reviews & re-reads, clarify Admin metadata vs. per-user scrobbling tokens), and refresh `web/docs.html` REST API, sync, format, and env var docs.

## Testing & Verification Strategy

- Follow `AGENTS.md`: pure domain logic in `app/*.py` (zero FastAPI/Starlette imports; enforced by `scripts/test_architecture.py`), MCP calling domain modules directly without lazy route imports, and dynamic SW asset injection via `app/assets.py`.
- Each ticket must add or update targeted behavioral tests under `scripts/test_*.py` / `scripts/test_*.mjs`, run `bash scripts/check.sh --only <test-file>` during iteration, and pass `bash scripts/check.sh` (plus `--e2e` / `--browser` when UI/reader/sync flows change).
- All local live tests must isolate data using `BOOKPLATE_DATA_DIR=$(mktemp -d)`.

## Ticket Breakdown

| # | Ticket | Blocked by | Pillar |
|---|---|---|---|
| 01 | [Shelf Owner Editing, Reversible Trash & Lossless Replace](issues/01-ownership-trash-and-lossless-replace.md) | None | Catalog & Sharing |
| 02 | [Work Group Journal Sync, Editions & Reading Journal Unification](issues/02-work-group-editions-and-journal-unification.md) | 01 | Catalog & Journal |
| 03 | [Personal Tags, Scoped Search, Smart Shelves, Bulk Ops & Metadata Locking](issues/03-personal-tags-scoped-search-smart-shelves-and-metadata.md) | 02 | Catalog & Metadata |
| 04 | [Public Link Boundaries & Book Club Coherence](issues/04-public-links-and-book-club-boundaries.md) | 01 | Sharing & Book Club |
| 05 | [Reader TTS, PDF/CBZ Parity & Non-English Vocab Capture](issues/05-reader-tts-formats-and-vocab-capture.md) | None | Reader |
| 06 | [Offline Reading Precaching & IndexedDB Sync Outbox](issues/06-offline-reading-and-sync-outbox.md) | 04, 05 | Reader & Offline |
| 07 | [Active Reading Sessions, Timezone, Daily Review & Unified Exports](issues/07-active-reading-sessions-timezone-notebook-and-daily-review.md) | 02, 06 | Activity & Notebook |
| 08 | [Book Store, Account Pool, Wishlist Loop & Per-Source Download Workers](issues/08-book-store-account-pool-and-per-source-queue.md) | None | Store & Queue |
| 09 | [AI Assistant Tool Parity, Rich Context & Action Cards](issues/09-ai-assistant-parity-and-action-cards.md) | 02, 08 | AI Assistant |
| 10 | [Stock KOReader Sync, Kobo Hardening, Kindle & OPDS Polish](issues/10-device-sync-koreader-kobo-kindle-and-opds.md) | 07 | Device Sync |
| 11 | [Auth/OIDC, Broadcast Scoping, Watch Folder & Admin IA](issues/11-auth-broadcast-watch-folder-and-admin-ia.md) | 01, 10 | Auth & Admin |
| 12 | [MCP Parity, Hardcover Hardening & In-App Docs Refresh](issues/12-mcp-parity-hardcover-and-docs.md) | 02, 07, 08, 10 | Integrations & Docs |

## Tier 2 Backlog (Deferred)

Explicitly deferred net-new capabilities captured during the review for future specs:

- **Catalog & Organization:** Shareable **Smart Shelves**; batch arbitrary metadata editor (multi-book Series/Author/Category editing); dedicated Duplicate Finder & comparison screen.
- **Reader & Notebook:** Server-synced per-user **Reading Profiles** with named presets (Day/Night/Study); multi-theme & aspect-ratio **Quote Cards** (plus Notebook preview modal); cross-note `[[wiki-links]]` and backlinks.
- **Book Store & AI:** Hard per-user daily Z-Library quota caps; server-synced multi-thread **AI Assistant** conversation history.
- **Device Sync:** Multi-device **Kobo Sync** tokens with independent shelf scopes; over-the-wire Kobo annotations and ratings sync; MOBI/AZW3/CBZ → Kindle format conversion.
- **Auth, Admin & Integrations:** Full user deletion/offboarding with ownership transfer and erasure; self-service SMTP password reset flow; full library archive (`.zip`) backup and restore; two-way **Hardcover** pull/import; Admin MCP tools.

## Comments

- Resolved all 12 Tier 1 tickets (`01`–`12`) on `feat/feature-improvements`.
- Addressed all two-axis code review findings (Standards + Spec) in `0c4560f` (merged in `f9eea98`).
- Fixed time-of-day timezone window flake in `scripts/test_stats.py` in `64d6db4`.
- Verification: `scripts/check.sh` PASS (ruff, `node --check`, 23/23 Node UI suites, 41/41 Python suites), `scripts/check.sh --e2e` PASS (87 passed, 0 failed on `f9eea98`), `scripts/check.sh --browser` PASS (50 passed, 0 failed on `f9eea98`).
