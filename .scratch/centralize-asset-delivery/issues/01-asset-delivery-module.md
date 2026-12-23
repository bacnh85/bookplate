# 01: Build server-side Asset Delivery module with transitive fingerprinting and dynamic service worker stamping

**What to build:** A server-side Asset Delivery module replacing the plain static mount that computes stat-cached transitive content hashes across frontend assets, automatically stamps local URLs in served HTML, JavaScript (static and dynamic imports), and the service worker (version plus stamped precache shell auto-discovering helper modules), and sets immutable vs. no-cache headers appropriately.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Asset Delivery module hashes frontend assets with stat-based change detection so local edits roll hashes without restarting the server
- [x] JavaScript rewriting stamps local and relative static and dynamic imports (including vendored reader scripts) and computes transitive hashes over rewritten output so leaf edits roll parent hashes
- [x] HTML rewriting stamps stylesheet and script URLs without modifying inline script bodies, preserving SHA-256 Content-Security-Policy hashes
- [x] Service worker delivery stamps precache shell URLs, auto-discovers frontend helper modules, and derives the cache version string from the rendered shell hash
- [x] Requests matching the current content hash receive immutable long-lived Cache-Control headers, while HTML entrypoints, the service worker, and unstamped requests receive no-cache headers
- [x] Behavioral tests using FastAPI TestClient against a temporary asset directory verify stamping, transitive leaf updates, hot-edit detection, service worker shell/version parity, headers, and CSP preservation

## Comments

- Implemented in `772de7a` (`app/assets.py`, `app/main.py`, `scripts/test_assets.py`), merged into `feat/centralize-asset-delivery` at `aa15278`.
- Code-review fix pass (`d380420`, merged at `3f09240`) extended HTML rewriting to stamp inline `<style>` `@font-face` `url(...)` references so they match `<link rel="preload">` and `/sw.js` precache URLs, deduplicated dependency validation and JS import-rewriting branches, reused `ext` in `__call__`, renamed `tainted` to `saw_cycle`, and extracted `_parse_sw` / `_bump_mtime` helpers in `scripts/test_assets.py`.
