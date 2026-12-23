# 02: Route web reader, Kobo, and KOReader progress sync through Reading Activity

**What to build:** Rewire web reader progress, Kobo reading-state sync, and KOReader progress sync to call the single Reading Activity progress seam with their respective locator-merge policies and status hints, removing stray progress and status SQL from those handlers.

**Blocked by:** 01: Build transport-agnostic Reading Activity module with unified state machine and stats/goals

**Status:** resolved

- [x] Web reader progress endpoint delegates to Reading Activity with replace locator mode and dispatches scrobble payloads in the background on status transitions
- [x] Kobo reading-state sync delegates to Reading Activity with preserve-EPUB-CFI locator mode and explicit Kobo status hints, removing direct progress and status SQL from the Kobo router
- [x] KOReader progress sync delegates matched books to Reading Activity with keep-locator mode, removing direct progress SQL from the KOReader router
- [x] Forward progress from Kobo and KOReader now logs **Reading Sessions** (counting toward streaks, stats, and daily goals) and auto-fills start/finish dates consistently
- [x] Existing and new web, Kobo, KOReader, and stats tests pass

## Comments

- Implemented in `c9f1c3c` (`app/main.py`, `app/routers/kobo.py`, `app/routers/koreader.py`, `scripts/test_progress.py`, `scripts/test_kobo.py`, `scripts/test_phase4.py`), merged into `feat/unify-reading-activity` at `179f7ad`.
- Code-review hardening applied in `752e776` (shared `journal_router.schedule_scrobble`, domain error mapping with `from exc` in `ko_put_progress`, `put_progress`, and `kobo_put_reading_state`, and restored Kobo 404-before-400 ordering), merged at `8b47ec9`.
