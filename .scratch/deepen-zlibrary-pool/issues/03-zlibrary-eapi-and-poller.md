# 03: Fold EAPI library/booklists and quota polling into the deepened Z-Library module

**What to build:** Bring EAPI endpoint probing (My Library and Booklists) and background **Account Pool** quota polling inside the deepened Z-Library module over the same explicit account context and injected transport seam.

**Blocked by:** 02: Build deepened Z-Library core with explicit CLI transport seam and Account Pool

**Status:** resolved

- [x] EAPI library and booklists probing runs through the deepened Z-Library module's injected HTTP transport adapter using the explicit account session directory
- [x] Missing or expired EAPI sessions trigger one serialized CLI re-login on that account before retrying, and negative endpoint probes cache cleanly without caching transient missing-session failures
- [x] Background quota poller refreshes only stale enabled **Account Pool** accounts, records failures per account without crashing the loop, and exposes a clean pool quota aggregate for callers
- [x] Interface-level tests using the fake CLI and EAPI transport adapter cover discovery caching, auth re-login retry, empty-pool errors, and quota poller TTL skipping

## Comments

- Implemented in `f3c45f5` (`app/sources/zlibrary.py`, `scripts/test_zlibrary.py`), merged into `feat/deepen-zlibrary-pool` at `c7c1836`.
- Code-review fix pass (`950368b`, merged at `82345ff`) extracted `_ensure_eapi_session()` so corrupt or cookie-less `session.json` triggers a serialized CLI re-login and refreshes cookies without caching negative probe outcomes, and updated tests to assert the login call and recovery.
