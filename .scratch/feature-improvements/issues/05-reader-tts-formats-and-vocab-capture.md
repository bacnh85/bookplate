# 05: Reader TTS, PDF/CBZ Parity & Non-English Vocab Capture

**What to build:** Fix reflowable TTS sentence highlighting and mid-chapter page turning, add Neural TTS lookahead prefetch, enable PDF TTS and scroll toggle, make CBZ page-index bookmarks work cleanly while hiding highlight UI, and unblock non-ASCII **Vocabulary** capture in the reader.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Fix reflowable TTS (`web/reader.js:963-1064`, `web/foliate-js/tts.js:244-275`, `web/foliate-js/view.js:584-589`): start playback from `tts.from(view.lastLocation.range)`, call `scrollToAnchor(range, true)` so pages turn mid-chapter, and invoke `ttsHighlight` on the active spoken sentence during playback.
- [x] Add 1–2 sentence lookahead audio prefetch in `speakSSMLNeural` (`web/reader.js:972-1007`), and relax or batch Neural TTS rate limiting (`app/routers/reader_tools.py:164`) so fast playback (1.5×–2×) does not stall or trip HTTP 429.
- [x] Enable Read Aloud TTS on PDFs using `book.getPageText(i)` (`web/foliate-js/pdf.js:230`) and expose a Pages/Scroll flow toggle (plus `#profile-status`) when `view.isFixedLayout === true` for PDFs (`web/reader.js:1218-1220`).
- [x] Support working page-index bookmarks on CBZ (`web/js/reader_format.js:426-463`, `web/reader.js:440-453,763-781`) so clicking a saved CBZ bookmark in `#anno-panel` jumps to that page and persists across reloads, while hiding text-highlight/underline controls.
- [x] Allow `define_word` (`app/main.py:1396-1414`) and `#sel-define` (`web/reader.js:597-635`) to accept non-ASCII characters (Vietnamese, accented European, CJK, Cyrillic) gracefully, and keep `#dict-save-vocab` visible even when no dictionary definition or AI translation is returned so any word/phrase can be saved directly to **Vocabulary** with context.
- [x] Fix saving from `#sel-translate` (`web/reader.js:698`) to present an editable word/phrase input instead of silently stuffing up to 200 characters into `vocab_items.word`.
- [x] Add/update tests in `scripts/test_reader_format.mjs`, `scripts/test_reader_tools.py`, and `scripts/test_reader_tools_ui.mjs`. *(Note: if anything under `web/foliate-js/` changes, handle vendored cache-busting per `README.md`.)*

## Comments

- Resolved on `feat/feature-improvements` (impl `b7e5d84`, merge `06ef13e`, review fixes `0c4560f`; review fixes merged in `f9eea98`).
