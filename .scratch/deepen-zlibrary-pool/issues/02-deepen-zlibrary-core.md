# 02: Build deepened Z-Library core with explicit CLI transport seam and Account Pool

**What to build:** Consolidate **Account Pool** management, quota caching, usage ledgering, CLI session lifecycle with mirror auto-heal, search failover across pooled accounts, and pool-rotating downloads into the single deepened Z-Library module behind an explicit internal CLI transport seam with zero ambient global state.

**Blocked by:** 01: Add quota-exhaustion error and shared size parser to the Book Source seam

**Status:** resolved

- [x] Deepened Z-Library module owns **Account Pool** CRUD, legacy seeding compatibility, round-robin account selection, quota snapshots, and usage ledger recording
- [x] Explicit account context flows directly into an injected CLI transport seam (production subprocess adapter vs. fake test adapter) with no ambient global active-account state
- [x] CLI session lifecycle handles initial login, domain-change re-login, auth-error single retry, and mirror auto-heal via doctor probing persisted to the account row
- [x] Search fails over to the next enabled pooled account on account/authentication errors while surfacing network/mirror errors after auto-heal
- [x] Download rotates across enabled pooled accounts, skips or rotates on quota-shaped failures (including dry-account no-file-link responses), decrements cached quota, logs filename or book identifier in the usage ledger, and raises the typed quota-exhaustion error when all accounts are dry
- [x] Pool-only mode drops the retired host-session fallback and raises a configuration error when no pooled account is enabled
- [x] Interface-level behavioral tests using a fake transport adapter and temporary SQLite database verify all core behaviors

## Comments

- Implemented in `15017ca` (`app/sources/zlibrary.py`, `scripts/test_zlibrary.py`), merged into `feat/deepen-zlibrary-pool` at `2ab8d3d`.
- Code-review fix pass (`950368b`, merged at `82345ff`) added `_ACCOUNT_UPDATE_COLS` SQL allowlist, consistent `ValueError` on duplicate-email patch, `remove_account()` serialized under `_lock`, missing-account guards on `snapshot`/`note_failure`, lock-gap account context refresh in `download()`, shared `_build_quota_entry()` with `checked_at` refresh and `exhausted` ledger event on `QUOTA_ERR`, tightened `_classify_auth_error()` shared across `_login()` and `_search_for()`, `clear_error()` and missing-CLI `SourceConfigError` propagation in `search_page()`, shared `_relogin()`, and `OSError` tolerance in `CliZlibTransport.download()` progress polling.
