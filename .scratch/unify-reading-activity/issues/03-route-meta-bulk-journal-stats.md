# 03: Route book meta, bulk actions, journal read logs/importers, and stats/goals through Reading Activity

**What to build:** Rewire manual book metadata updates, bulk status/delete actions, journal read logs and CSV/Calibre importers, and reading stats/goals endpoints to delegate to Reading Activity (and shared book removal for bulk delete), removing all remaining stray writes to reading tables.

**Blocked by:** 01: Build transport-agnostic Reading Activity module with unified state machine and stats/goals

**Status:** resolved

- [x] Manual book metadata endpoint delegates to Reading Activity and dispatches returned scrobble payloads via background tasks
- [x] Bulk status updates delegate to Reading Activity inside one transaction (auto-filling start/finish dates and dispatching scrobble payloads), and bulk delete delegates to the shared book-removal helper
- [x] Journal read-log create/delete and CSV/Calibre metadata merges delegate to Reading Activity with zero stray metadata SQL remaining in the journal router
- [x] Reading stats and reading goals endpoints both read from Reading Activity so yearly finished counts include manually marked read books and imports
- [x] All backend, frontend, and lint checks pass

## Comments

- Implemented in `2337e62` (`app/main.py`, `app/routers/journal.py`, `app/routers/goals.py`, `scripts/test_meta.py`, `scripts/test_phase3.py`, `scripts/test_stats.py`, `scripts/test_phase4.py`, `scripts/test_journal_import.py`), merged into `feat/unify-reading-activity` at `0219c3d`.
- Note: the sole remaining `user_book_meta` reference in `app/routers/journal.py` is the read-only tags query in `list_tags` (line 98); zero direct writes remain.
- Code-review hardening applied in `752e776` (shared `journal_router.schedule_scrobble`), merged at `8b47ec9`.
