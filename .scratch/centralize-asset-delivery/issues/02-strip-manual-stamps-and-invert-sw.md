# 02: Strip manual version stamps, invert service worker to an offline allowlist, and replace version-pin tests

**What to build:** Remove all manual version query stamps from HTML and JavaScript source files, invert the service worker's API caching from the 21-prefix denylist to an explicit offline-safe GET allowlist, and delete obsolete manual version-pin assertions across legacy frontend test files.

**Blocked by:** 01: Build server-side Asset Delivery module with transitive fingerprinting and dynamic service worker stamping

**Status:** resolved

- [x] All hand-edited asset version query stamps are removed from HTML pages, application scripts, reader scripts, and vendored reader modules on disk
- [x] Service worker API caching uses an explicit allowlist covering only offline-safe library and reader read endpoints (shelf list, book detail, cover, file, annotations, collections, and custom fonts) and fails closed for all other and future API paths
- [x] Node behavioral tests verify the service worker allowlist accepts offline-safe endpoints (including query strings) and rejects sensitive, mutating, and unknown future API paths
- [x] Manual version-stamp and hardcoded cache-version regex assertions are removed from all legacy frontend test files while non-versioning structural checks stay green
- [x] All backend, frontend, and CI syntax checks pass

## Comments

- Implemented in `55b9d12` (stripped manual `?v=N` stamps from 8 `web/` files leaving only the 3 dynamic `cover?v=${...}` DB tokens in `web/app.js`, inverted `web/sw.js` to a fail-closed allowlist, added `scripts/test_sw_allowlist.mjs`, updated 10 legacy test files), merged into `feat/centralize-asset-delivery` at `7a3eae9`.
- Code-review fix pass (`d380420`, merged at `3f09240`) tightened `/api/fonts` in `web/sw.js` to match `app/routers/reader_tools.py` (single flat `.woff2`/`.ttf`/`.otf` filename, rejecting percent-encoded traversal, nested paths, and dotfiles) and extracted `BOOK_FILE_RE`.
