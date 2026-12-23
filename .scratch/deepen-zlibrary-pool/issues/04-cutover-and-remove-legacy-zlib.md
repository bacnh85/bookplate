# 04: Cut over routes and download worker, remove legacy Z-Library files, and replace monkeypatch tests

**What to build:** Wire all store search, quota aggregate, admin **Account Pool**, history, library, booklists, startup poller, and **Download Queue** worker calls exclusively through the deepened Z-Library and **Book Source** interfaces, delete the three legacy top-level Z-Library files and worker special cases, and replace the legacy monkeypatch tests.

**Blocked by:** 01: Add quota-exhaustion error and shared size parser to the Book Source seam, 02: Build deepened Z-Library core with explicit CLI transport seam and Account Pool, 03: Fold EAPI library/booklists and quota polling into the deepened Z-Library module

**Status:** resolved

- [x] **Download Queue** worker dispatches Z-Library downloads through the uniform **Book Source** interface with zero Z-Library branches, removing the dedicated download helper and internal stop-job exception
- [x] Store search and startup poller use the deepened Z-Library module directly, removing the import-time search override hook and helper wrappers in the main application module
- [x] Quota limits endpoint returns an empty HTTP 200 aggregate when the **Account Pool** is empty, while live single-account admin probes return HTTP 503
- [x] Legacy top-level Z-Library client, account pool, and EAPI modules are deleted with zero remaining imports anywhere in the repository
- [x] Legacy monkeypatch-heavy Z-Library tests are replaced by the clean interface-level behavioral test suite, and all backend, frontend, and lint checks pass

## Comments

- Implemented in `d1c5630` (+505/-2191 across 13 files; deleted `app/zlib_accounts.py`, `app/zlib_client.py`, `app/zlib_eapi.py`, `scripts/test_zlib.py`, `scripts/test_zlib_accounts.py`), merged into `feat/deepen-zlibrary-pool` at `a864ca1`.
- Code-review fix pass (`950368b`, merged at `82345ff`) aligned `me()` `sources.zlib_domain` with pool-only mode, made `admin_zlib_account_delete` await `remove_account()`, updated `admin_zlib_account_patch` to map `ValueError` to HTTP 409, and cleaned up stale prose in `README.md`.
