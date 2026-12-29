# 11: Auth/OIDC, Broadcast Scoping, Watch Folder & Admin IA

**What to build:** Fix **Single Sign-On** `auto_link="email"`, clarify/extend `logout-all` and **API Token** telemetry, upgrade **Broadcast** with recipient scoping and Kindle opt-out, give **Watch Folder** its own complete Admin section with `_failed/` error visibility, and reorganize Admin Settings with a System Diagnostics view and expanded GC.

**Blocked by:** 01, 10

**Status:** resolved

- [x] Fix `oidc.py:490-491` so `auto_link="email"` matches `users.email` (falling back to `users.username` for legacy email-shaped usernames), and write **Audit Log** entries for self-service **Single Sign-On** link/unlink.
- [x] Clarify `#logout-all-btn` copy (`web/app.js:4183`) and add an optional checkbox on `POST /api/auth/logout-all` to also revoke **API Tokens** and **Kobo Sync** tokens; add `last_used_at`, optional `expires_at`, token prefix display, and **Audit Log** entries on **API Token** create/revoke (`app/db.py:283-289`, `app/auth.py`, `app/main.py:834-861`).
- [x] Upgrade **Broadcast** (`app/broadcast.py`, `app/routers/broadcast.py`, `web/index.html`, `web/app.js`): unify naming to **Broadcast** (replacing `"Email to all…"`), add recipient selection (specific users or all active), add a per-user Kindle **Broadcast** opt-out preference, add **Retry failed recipients**, and enforce `deleted_at IS NULL` / visibility guards.
- [x] Move **Watch Folder** out of the **Single Sign-On** section into its own Admin Settings section (`web/index.html:525`), add the `ingest.user_id` target user picker, enable recursive subdirectory scanning (`app/ingest_watch.py:48-50`), persist and display `_failed/` quarantine errors (instead of swallowing exceptions at line 72) with **Retry** and **Scan now** actions.
- [x] Rename Settings sub-tab `"Kindle devices"` (`web/index.html:431`) to **Devices & Sync** (housing **Send to Kindle**, **Kobo Sync**, **KOReader Sync**, and **OPDS Catalog** setup info).
- [x] Split the monolithic Admin Settings tab into focused navigable sections, replace legacy `"Ebook Manager"` branding (`app/main.py:92`, `app/opds.py:86`) with `"Bookplate"`, add a **System Diagnostics** summary (disk usage breakdown across books/covers/linearized/DB, background worker health, version/commit), label **Backup** clearly as DB-only (excluding book files/covers), extend `POST /api/admin/gc` to report/clean `tmp/` and `_failed/` plus return listed files in UI, and add search/filter/pagination to **Audit Log** (`app/routers/ops.py`).
- [x] Add/update tests in `scripts/test_oidc.py`, `scripts/test_admin.py`, `scripts/test_tokens.py`, `scripts/test_broadcast.py`, `scripts/test_broadcast_ui.mjs`, and `scripts/test_security.py`.

## Comments

- Resolved on `feat/feature-improvements` (impl `0f346f5`, merge `67670de`, review fixes `0c4560f`; review fixes merged in `f9eea98`).
