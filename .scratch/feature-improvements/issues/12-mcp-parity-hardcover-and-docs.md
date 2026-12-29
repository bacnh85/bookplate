# 12: MCP Parity, Hardcover Hardening & In-App Docs Refresh

**What to build:** Wire **Hardcover Scrobbling** into MCP reading updates, close MCP tool and parameter parity gaps, harden one-way **Hardcover Scrobbling** matching and error visibility, and update `web/docs.html` to reflect the full current REST API, sync protocols, formats, and environment variables.

**Blocked by:** 02, 07, 08, 10

**Status:** resolved

- [x] Wire `journal_router.schedule_scrobble(res.scrobble)` inside MCP `update_book_journal` and `update_reading_progress` (`app/mcp_server.py:544-576,749-760`), preserving existing return dict shapes asserted by `scripts/test_mcp.py`.
- [x] Close MCP parity gaps (`app/mcp_server.py`): add `get_me`, `list_sources`, `get_zlib_limits`, **Kobo Sync** config/token tools, `bulk_books`, `update_vocab`, `export_vocab`, and `get/update_review_settings`; add `tags`, `favorited`, and `review_state` to `create_annotation`/`update_annotation`; add shelf-dedup (`in_library`) and pagination to `search_store`; add status/format/sort/`group_editions` filters to `search_library` (calling domain modules directly with zero lazy route imports).
- [x] Harden one-way **Hardcover Scrobbling** (`app/routers/journal.py:720-820`, `web/index.html:489,646-659`): surface failures (`last_error`, `last_error_at`) in Settings instead of swallowing exceptions silently, require verified ISBN or title+author match instead of blind `docs[0]`, add **Test connection** buttons for both Admin metadata key and per-user scrobbling token, clarify the two Hardcover token labels (metadata enrichment vs. personal scrobbling), and sync reviews and **Read Entries** (re-reads).
- [x] Refresh `web/docs.html`: update the REST API reference (all current endpoints across Kobo, KOReader, OPDS 2.0/sub-feeds, Trash, Goals, Stats, Notebook, Vocab, Daily Review, Smart Shelves, Wishlist, Public Links, Sharing, Authors, Editions, Replace, Bulk, Metadata Match/Locks, Journal, Importers, Hardcover, OIDC, Ops/Backup/GC, Custom Fonts, Watch Folder), fix Kindle format docs (EPUB/PDF/FB2), add KOReader & Watch Folder sections, organize `send_to_kindle` next to `list_kindle_devices` in the MCP table, and update the self-hosting env var table (`BOOKPLATE_TRUST_PROXY`, `BOOKPLATE_ALLOW_LOCAL_LOGIN`, `BOOKPLATE_MAX_UPLOAD_MB`, `BOOKPLATE_MCP_MAX_UPLOAD_MB`, `BOOKPLATE_INGEST_WATCH`).
- [x] Update stale `README.md` claims where needed (e.g., series editing via AI, **Download Queue** per-source/account-pool wording, **Book Store** language/formats).
- [x] Add/update tests in `scripts/test_mcp.py`, `scripts/test_architecture.py`, `scripts/test_journal_ui.mjs`, and `scripts/test_frontend.py`.

## Comments

- Resolved on `feat/feature-improvements` (impl `923c79a`, merge `a7ccd37`, review fixes `0c4560f`; review fixes merged in `f9eea98`).
