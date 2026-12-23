# 01: Add quota-exhaustion error and shared size parser to the Book Source seam

**What to build:** Extend the shared **Book Source** seam with a typed quota-exhaustion error (carrying reset timing) and shared size-string parsing, and update the **Download Queue** worker to handle quota-exhausted sources generically.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Shared **Book Source** seam defines a typed quota-exhaustion error carrying an optional reset timestamp
- [x] Size-string parsing helper lives on the shared **Book Source** seam and handles valid, malformed, and empty values safely
- [x] **Download Queue** worker catches quota-exhaustion errors from any **Book Source** adapter and transitions the job to quota-waiting with the reported reset time
- [x] Behavioral tests verify generic quota-waiting handling using a fake **Book Source** adapter without Z-Library-specific worker hooks
- [x] All existing backend and frontend test suites remain green

## Comments

- Implemented in `8a13fd6` (`app/sources/__init__.py`, `app/main.py`, `scripts/test_book_source_seam.py`), merged into `feat/deepen-zlibrary-pool` at `6810fdb`.
