# 04: Deepen AI Assistant & Action Cards module and replace source-slicing tests

**What to build:** A headless **AI Assistant** module owning bounded chat history, SSE streaming with abort and generation guards, session reset, and a headless **Action Card** controller for all five card types (delegating queue cards to **Download Queue**), wired into the AI dialog and replacing runtime source-slicing tests with direct interface tests.

**Blocked by:** 01: Introduce shared Client Transport module and wire it into the main app, 02: Extract headless Download Queue module and wire downloads dialog & Book Store

**Status:** resolved

- [x] **AI Assistant** consumes streamed replies through **Client Transport** (no raw fetch or stream decoding in the module), preserves stopped partial text on abort, and ignores stale chunks after clear/reset
- [x] Bounded conversation history persists via injected storage and clears cleanly via the module's session-reset hook on logout
- [x] Headless **Action Card** controller handles all five card types: queue (via injected **Download Queue**), collection creation (with conflict reuse and partial-book retry without re-creating), collection addition (with partial retry), metadata re-fetch, cover re-fetch, and field-update diff loading
- [x] Main app shell renders the AI dialog and **Action Cards** thinly from module state snapshots
- [x] Runtime source-slicing and mock-element test harness is replaced by direct behavioral ESM tests against the **AI Assistant** interface
- [x] CI syntax checks and offline precache include the new **AI Assistant** module, and all test suites pass

## Comments

- Implemented in `4d0a0ed` (`web/js/ai_assistant.js`, rewritten `scripts/test_ai_ui.mjs`, updated `scripts/test_phase3_ui.mjs`), covering all 6 Action Card types (`queue`, `collection_create`, `collection_add`, `remetadata`, `refetch_cover`, `update_meta`), merged into `feat/deepen-frontend-hotspots` at `f753eeb`.
- Code-review fix pass (`bf75e59`, merged at `39fd616`) separated `sessionGen` from `streamGen` so sending a new message mid-apply or mid-diff never strands `card.busy = true` or drops completions, encoded `book_id` with `encodeURIComponent`, extracted shared reset logic, and stopped `renderAi` from auto-scrolling on card updates.
