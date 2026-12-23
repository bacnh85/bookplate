# 01: Build transport-agnostic Reading Activity module with unified state machine and stats/goals

**What to build:** A deep, transport-agnostic Reading Activity module owning all **Reading Progress**, **Reading Session**, **Reading Status**, read-log reread count, and metadata-merge state transitions plus unified reading stats and goals queries, verified directly on SQLite.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Reading Activity module has zero FastAPI dependencies, raises domain exceptions for missing visibility or empty updates, and accepts an optional database connection for caller-managed transactions
- [x] Unified progress recording clamps percentage, enforces explicit locator-merge modes (replace, preserve EPUB CFI, keep), logs capped **Reading Sessions** on forward progress (with optional explicit duration), applies status transitions and optional Kobo status hints without overwriting explicit choices, and auto-fills empty start/finish dates
- [x] Unified metadata update, importer merge, and read-log create/delete operations enforce rating/tag normalization, start/finish date auto-fill, and reread-count invariants
- [x] Progress and metadata updates return a structured scrobble payload whenever status, rating, or dates change
- [x] Unified finished-this-year calculation deduplicates books completed via 100% **Reading Progress** or read **Reading Status** finished this year and powers both stats and goals summaries
- [x] Behavioral Python tests verify every invariant directly against an isolated temporary SQLite database

## Comments

- Implemented in `5b9b314` (`app/reading_activity.py`, `app/services.py`, `scripts/test_reading_activity.py`), merged into `feat/unify-reading-activity` at `aa2a9ad`.
- Code-review hardening applied in `752e776` (exported `book_visible` from `app/reading_activity.py` and re-exported in `app/services.py`, extracted `_read_meta_row`/`_upsert_meta_row`, hardened `cfi=None` and `bool`/float inputs, simplified `delete_read_log`), merged at `8b47ec9`.
