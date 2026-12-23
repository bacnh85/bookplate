# 02: Extract headless Download Queue module and wire downloads dialog & Book Store

**What to build:** A standalone, headless **Download Queue** module owning unified book enqueuing across arbitrary **Book Sources**, automatic instant-fail retry, polling lifecycle, quota refresh coordination, retry/cancel actions, and session reset — wired into the downloads dialog and **Book Store** and tested through its interface.

**Blocked by:** 01: Introduce shared Client Transport module and wire it into the main app

**Status:** resolved

- [x] Unified enqueue supports any **Book Source** identifier, retries once immediately if the initial response is failed, and returns the honest post-retry job state
- [x] Queue polling starts automatically while non-terminal jobs exist or the downloads dialog is open and stops when idle
- [x] Quota refresh triggers when a tracked job transitions to done or failed or when the downloads dialog opens, without redundant polling during steady downloads
- [x] Retry and remove job operations update queue state and badge count immediately
- [x] Main app shell binds the downloads dialog, badge, and **Book Store** status mirroring thinly to **Download Queue** state snapshots
- [x] Behavioral Node tests drive the **Download Queue** interface with in-memory transport and fake clock adapters covering enqueue retry, arbitrary sources, polling lifecycle, quota refresh, and session reset
- [x] CI syntax checks and offline precache are updated, and all existing test suites pass

## Comments

- Implemented in `ebd91c0` (`web/js/download_queue.js`, `scripts/test_download_queue.mjs`), merged into `feat/deepen-frontend-hotspots` at `169b97e`.
- Code-review fix pass (`bf75e59`, merged at `39fd616`) cleared stale quota text on error, added `quotaLoading` guard so unrelated queue notifications do not blank `"Checking daily quota…"`, upserted initial `failed` jobs before auto-retry, reused `upsertJob` in `retryJob`, and switched `mirrorDetail` to `downloadQueue.getJob`.
