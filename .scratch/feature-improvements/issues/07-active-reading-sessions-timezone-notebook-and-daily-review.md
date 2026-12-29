# 07: Active Reading Sessions, Timezone, Daily Review & Unified Exports

**What to build:** Track **Reading Sessions** via explicit active reading time (additive, with `%`-delta fallback), add a per-user timezone setting for stats/streaks/**Reading Goals**, fix Home *"Continue Reading"*, polish **Daily Review** and **Vocabulary**, and unify **Annotation**/**Notebook** exporters.

**Blocked by:** 02, 06

**Status:** resolved

- [x] Add optional explicit active duration (`duration_sec` / `session_minutes`, idle-capped) to `reading_activity.record_progress` (`app/reading_activity.py`), emitting idle-capped active heartbeats from `web/reader.js` / `web/js/reader_progress.js` even when integer `%` has not changed; keep existing historical rows untouched and fall back to `%`-delta estimation only when no duration is reported.
- [x] Add a per-user timezone setting (e.g., IANA tz name, defaulting to UTC) and apply it across streaks, today/month/year stats, and daily/yearly **Reading Goals** (`app/reading_activity.py:811-897`, `app/routers/goals.py`, `web/index.html`, `web/app.js`).
- [x] Filter `top_books` in `get_reading_stats` (`app/reading_activity.py:854`) by `visible_book_ids_sql` so trashed/revoked books do not appear in reading statistics.
- [x] Fix Home *"Continue Reading"* (`web/app.js:3788`) to include books with `status === "reading"` at `0%` and exclude books marked `dnf` or `read`.
- [x] Polish **Daily Review** (`app/notebook.py:1333-1565`, `web/js/notebook.js:543-654`): add keyboard shortcuts (`Space` to reveal, `1–4` to rate), show next interval previews on rating buttons, re-queue `"Again"` intraday within the active session, add **Undo** for the last review/archive action, and add an **Archived** filter + **Unarchive** action.
- [x] Enforce `visible_book_ids_sql` and `include_external` in **Vocabulary** queries (`app/notebook.py:276,369,1309,1447`), add a book filter dropdown + JSON export button to the **Vocabulary** tab (`web/index.html:338-357`, `web/js/notebook.js`), and display the unlinked external banner when Kobo `WordList` vocab exists for books with 0 highlights.
- [x] Unify `export_annotations` and `export_notebook` (`app/notebook.py:680-908`) so single-book Obsidian/Markdown exports include **Notebook Tags**, `favorited`, and bookmark notes; filtered **Notebook** exports include book YAML frontmatter; and Readwise JSON emits `{"highlights": [...]}` with tags (update reader `#anno-panel` with JSON export + `"Open in Notebook"`).
- [x] Add/update tests in `scripts/test_reading_activity.py`, `scripts/test_stats.py`, `scripts/test_notebook.py`, `scripts/test_notebook_domain.py`, and `scripts/test_notebook_ui.mjs`.

## Comments

- Resolved on `feat/feature-improvements` (impl `c2df1bc`, merge `5d17c24`, review fixes `0c4560f`, timezone test fix `64d6db4`; review fixes merged in `f9eea98`).
