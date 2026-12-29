# 09: AI Assistant Tool Parity, Rich Context & Action Cards

**What to build:** Bring **AI Assistant** tool coverage, **Shelf** context, and **Action Cards** into parity with Bookplate's features (including `series`, **Reading Journal**, and **Wishlist**), emit streaming tool-call progress events, persist **Action Cards** in local history, and add error retry plus an Admin *"Test AI"* probe.

**Blocked by:** 02, 08

**Status:** resolved

- [x] Add a `search_library` tool to `app/ai.py` so the **AI Assistant** accurately answers `"Do I have X?"` on libraries larger than 200 books.
- [x] Enrich `_library_context` (`app/main.py:1266-1299`) with **Reading Status**, **Reading Progress**, ratings, **Personal Tags**, **Series**, **Wishlist**, and **Reading Goals** summary so recommendations (`"What should I read next?"`) reflect what the user is reading, finished, loved, or DNF'd.
- [x] Wire `ext`, `lang`, and `"all"` federated search plus quota-aware fallback (suggest/try LibGen when Z-Library quota is `0`) into AI `search_store` (`app/ai.py:107-113,165-170`, `app/main.py:1303`).
- [x] Expand `_valid_action` and UI execution (`app/ai.py:191-247`, `web/js/ai_assistant.js`): add `series` and `series_index` to `update_meta`, add **Reading Status**/**Reading Journal** updates (`status`, `rating`, `tags`), `wishlist_add`, and `collection_remove`; show source badge and `"On shelf ✓"` status on queue **Action Cards**; and add **Apply all** for multi-card proposals.
- [x] Emit structured tool-execution progress events in `ai_chat_stream` (`app/ai.py:390-470`) and render live status text (e.g., `"Searching Book Store…"`, `"Searching Notebook…"`) in `web/js/ai_assistant.js`.
- [x] Persist unapplied/applied **Action Cards** in `localStorage` chat history (`web/js/ai_assistant.js:18-56`) so cards survive page reloads, add a **Retry** button on stream errors (`web/js/ai_assistant.js:374-378`), relabel `"AI metadata assist"` to **AI Assistant & metadata**, and add an Admin **Test connection** endpoint/button.
- [x] Add/update tests in `scripts/test_ai.py` and `scripts/test_ai_ui.mjs`.

## Comments

- Resolved on `feat/feature-improvements` (impl `94dbeba`, merge `e88f872`, review fixes `0c4560f`; review fixes merged in `f9eea98`).
