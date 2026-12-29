# 10: Stock KOReader Sync, Kobo Hardening, Kindle & OPDS Polish

**What to build:** Make stock **KOReader Sync** work out of the box with a dedicated per-user sync key and bidirectional progress sync, harden **Kobo Sync** pagination/metadata/time-stats/safety, polish **Send to Kindle** sender visibility and SMTP test, and fix **OPDS Catalog** token auth, pagination, timestamps, and OPDS 2.0 navigation.

**Blocked by:** 07

**Status:** resolved

- [x] Compute and store KOReader partial MD5 (1024-byte chunks at `1024 * 4^i` offsets) on ingest (`app/storage.py`, `app/db.py`) with a lazy/startup backfill helper for existing books so stock KOReader `kosync` matches **Shelf** books out of the box.
- [x] Add a dedicated per-user **KOReader Sync** Password/Key under Settings → **Devices & Sync** (stored as its `kosync` MD5 hash — never storing an unsalted MD5 of the login password), update `_koreader_user` (`app/routers/koreader.py:14-29`) to accept standard `kosync` MD5 `x-auth-key` alongside backward-compatible `bp_` **API Tokens**, handle `POST /users/create` cleanly, add conflict/freshness checks, and make `ko_get_progress` fall back to/reconcile with `reading_progress` for bidirectional sync.
- [x] Harden **Kobo Sync** (`app/routers/kobo.py`): implement chunked pagination (`x-kobo-sync: continue`), emit `ChangedEntitlement` when title/authors/series/description/cover change, add an un-archive UI/API control for `kobo_synced_books.archived`, ingest `Statistics.SpentReadingMinutes` and process all entries in batched `ReadingStates`, add FB2→EPUB support if feasible or verify `_KOBO_FORMATS`, guard `_target_books` against emitting `DeletedEntitlement` for every book when a scoped **Collection**/**Smart Shelf** is deleted/unshared, and log token rotate/revoke to the **Audit Log**.
- [x] Polish **Send to Kindle** (`app/kindle.py`, `app/main.py`, `web/index.html`, `web/app.js`): expose `kindle.from` to non-admins in `GET /api/me` so users can whitelist it with Amazon, add an Admin SMTP **Test email** endpoint/button, and support renaming + setting a **default** Kindle device.
- [x] Polish **OPDS Catalog** (`app/auth.py:208-212`, `app/opds.py`, `app/routers/opds.py`): allow `bp_` **API Tokens** as Basic-auth passwords for local-password users too (not just SSO-only), replace hardcoded `<updated>2026-01-01T00:00:00Z</updated>` with dynamic timestamps, paginate **Collection**/**Smart Shelf**/**Series**/**Author** sub-feeds, split multi-author strings consistently with `library.list_authors`, and include **Smart Shelves** + native JSON links in `/opds/v2` navigation.
- [x] Add/update tests in `scripts/test_kobo.py`, `scripts/test_kobo_ui.mjs`, `scripts/test_phase4.py`, `scripts/test_tokens.py`, and `scripts/test_queue_and_kindle_domain.py`.

## Comments

- Resolved on `feat/feature-improvements` (impl `7251f70`, merge `c132dbb`, review fixes `0c4560f`; review fixes merged in `f9eea98`).
