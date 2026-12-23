# Deepen Frontend Hotspots (Book Store, Download Queue, AI Assistant)

**Status:** resolved

## Problem Statement

Users and maintainers face growing fragility in the web frontend whenever **Book Store**, **Download Queue**, **AI Assistant**, or Notebook features change. Dozens of mutable global variables share one monolithic script, shallow single-caller helper modules have been extracted solely to satisfy tests while real state-machine bugs stay trapped outside them, and frontend tests depend on regex scraping and runtime source slicing rather than exercising real behaviour. Meanwhile, Notebook deletion prompts accidentally fell back to blocking native browser dialogs, breaking the app's in-app dialog consistency.

## Solution

Extract **Book Store**, **Download Queue**, and **AI Assistant** into headless, zero-build vanilla ESM modules sitting above a shared Client Transport seam, leaving the main app shell responsible only for thin DOM wiring and view routing. Unify queue submission so **Book Store** and **AI Assistant** share identical retry and source-routing behaviour, inject the in-app confirmation dialog into Notebook, absorb shallow test-only helpers back into their owning modules, and replace source-slicing and internal-variable grep tests with interface-level behavioral tests run directly in Node.

## User Stories

1. As a reader browsing the **Book Store**, I want to search across one or all enabled **Book Sources** with debounced input so that typing does not flood the server with redundant requests.
2. As a reader browsing the **Book Store**, I want my selected **Book Source**, format filter, and language filter to persist across page reloads so that I do not have to re-select my preferences.
3. As a reader scrolling **Book Store** results, I want infinite scroll to load additional pages automatically and deduplicate books across pages and **Book Sources** so that I never see duplicate rows.
4. As a reader filtering **Book Store** results tightly, I want empty-page skipping to pause after three consecutive empty pages and offer a manual continue action so that infinite scroll does not spin endlessly.
5. As a reader searching multiple **Book Sources**, I want partial-source failures on a page to show a warning with a retry-page action without discarding results from healthy sources.
6. As a reader who starts a new search while an older search is still in flight, I want stale responses to be ignored so that old results never overwrite my current feed.
7. As a reader viewing a book's details in the **Book Store**, I want related books by the same author to load independently without canceling or corrupting my main search feed's pagination.
8. As a reader queuing a book from the **Book Store** or an **AI Assistant** **Action Card**, I want an immediate failed queue response to retry once automatically and report the honest final status (queued or error) so that failed downloads never falsely appear as queued.
9. As a reader using newly added or custom **Book Sources**, I want queuing to work for any source identifier without requiring a hardcoded frontend list.
10. As a reader tracking downloads, I want the **Download Queue** to poll while active jobs exist or while the downloads dialog is open, stop polling when idle, refresh daily quota when jobs finish or the dialog opens, and keep the header badge and **Book Store** row states synchronized.
11. As a reader managing the **Download Queue**, I want to retry failed jobs and remove non-running jobs and immediately see the updated queue state.
12. As a reader chatting with the **AI Assistant**, I want my conversation history to persist across reloads (capped to recent messages) and clear cleanly when I reset the chat or log out.
13. As a reader receiving a streamed response from the **AI Assistant**, I want incremental tokens to render as they arrive, with the ability to stop streaming mid-reply and preserve partial text marked as stopped.
14. As a reader who clears the **AI Assistant** chat while a stream is in flight, I want stale stream events from the previous turn to be ignored completely.
15. As a reader applying a queue **Action Card** from the **AI Assistant**, I want it to delegate through the shared **Download Queue** and update the queue badge and status consistently.
16. As a reader applying a create-collection **Action Card** when a collection with that name already exists, I want the **AI Assistant** to reuse the existing collection and add the requested books rather than failing with a conflict error.
17. As a reader applying a collection **Action Card** when some book IDs fail, I want partial failures to be reported clearly with a retry action that only retries the missing books without recreating the collection.
18. As a reader reviewing a metadata-correction **Action Card**, I want to see the current-to-proposed field diff fetched from my **Shelf** before clicking Apply.
19. As a reader applying metadata re-fetch, cover re-fetch, or field-update **Action Cards**, I want clear completion summaries and automatic view refresh without leaving stale controls enabled.
20. As a reader whose session expires during any JSON or streamed request, I want unauthorized responses to trigger a single consistent sign-out flow across the app.
21. As a reader signing out, I want **Book Store**, **Download Queue**, and **AI Assistant** to clear their own persisted session state cleanly without the logout routine knowing private storage keys.
22. As a reader deleting a highlight or vocabulary item in Notebook, I want an in-app confirmation dialog rather than a blocking browser-native confirm popup.
23. As a maintainer running tests, I want Node behavioral tests to exercise the real **Client Transport**, **Download Queue**, **Book Store**, and **AI Assistant** interfaces with zero build tools, zero npm dependencies, and zero fake-DOM boilerplate.

## Implementation Decisions

- **Zero-build vanilla ESM**: Keep the frontend strictly free of bundlers and npm dependencies. Internal imports between frontend modules use relative ESM specifiers so both browsers and Node 22+ load the exact same files directly.
- **Headless deep modules with thin DOM wiring**: Separate state, async workflows, timers, sequence/generation guards, deduplication, and error handling into headless factory modules exposing state snapshots and subscriber notifications. Keep DOM querying, event binding, and rendering thin in the main app shell.
- **Client Transport module**: Introduce a shared transport module owning JSON requests (CSRF header, same-origin credentials, structured error status/detail), SSE stream parsing into an async stream of typed delta/done/error events, and a single unauthorized callback hook. Scope adoption in this effort to the main app shell and the newly deepened modules (deferring the reader page to a separate effort).
- **Download Queue module**: Model **Download Queue** as its own deep module rather than burying it inside **Book Store**. Inject it into both **Book Store** and **AI Assistant**, plus the header downloads dialog. Own a single unified enqueue operation supporting arbitrary **Book Source** identifiers and single instant-fail retry returning the honest post-retry job state, plus polling lifecycle, retry/remove actions, quota refresh coordination, and session reset.
- **Book Store module**: Absorb the existing shallow store-feed helper module completely inside **Book Store** and delete the standalone helper file. Own source/format/language filter persistence, debounced search, sequence-guarded infinite-scroll pagination, cross-source deduplication, three-page empty-skip pause/resume, partial-source error warnings and same-page retry, decoupled related-author search with its own sequence guard, and session reset.
- **AI Assistant module**: Own bounded conversation history persistence, SSE streaming lifecycle with abort handling and generation guards, and a headless **Action Card** state machine covering all five card types (queue via injected **Download Queue**, collection creation with conflict reuse and partial retry, collection addition with partial retry, metadata re-fetch, cover re-fetch, and field-update diff loading), plus session reset.
- **Session reset ownership**: Each deepened module owns its own storage keys and exposes a session-reset method invoked on logout rather than centralizing private storage keys inside logout.
- **Notebook confirmation dialog seam**: Inject the in-app confirmation dialog port into Notebook initialization and replace both native confirm calls.
- **Deployment & CI hygiene**: Update CI syntax-check file lists and the offline precache list whenever frontend modules are added or removed.

## Testing Decisions

- **Replace, don't layer**: Delete the standalone store-feed helper, the runtime source-slicing harness, and internal-identifier regex assertions once interface-level behavioral tests cover those behaviours directly.
- **Single external seam**: Test each deepened module through its public interface by injecting in-memory **Client Transport**, storage, and clock/timer adapters — no fake DOM classes and no live network.
- **Modules tested**:
  - **Client Transport**: tested against an injected fetch stub covering CSRF headers, JSON errors, chunked SSE frame parsing, malformed frames, and unauthorized callbacks.
  - **Download Queue**: tested through its interface covering arbitrary-source enqueue, instant-fail retry success and persistent failure, polling start/stop rules, quota refresh triggers, retry/remove, and session reset.
  - **Book Store**: tested through its interface covering debounce cancellation, pagination, cross-source deduplication, three-page empty-skip pause/resume, partial-source retry, superseded search cancellation, decoupled related-author search, filter persistence, and session reset.
  - **AI Assistant**: tested through its interface covering history cap/persistence, SSE delta streaming, abort-to-stopped preservation, clear-mid-stream generation cancellation, and all five **Action Card** workflows (including conflict reuse, partial-book retry, and diff loading), plus session reset.
- **Retained static checks**: Keep genuine structural checks that protect markup and security invariants (unique element IDs, ARIA/accessibility markup, responsive CSS contracts, and zero native browser dialogs extended across all frontend modules including Notebook).
- **Prior art**: Existing Node ESM test scripts using Node's built-in assertion module and zero external dependencies.

## Out of Scope

- Refactoring the ebook reader page or re-homing PDF helper utilities out of the shared utilities module (tracked separately).
- Adopting the new **Client Transport** module inside the ebook reader page (tracked separately).
- Splitting lower-churn panels in the main app shell (Shelf grid, Admin, Settings, Kobo, Smart Shelves).
- Centralizing server-side asset fingerprinting or changing the service worker's API caching policy (tracked separately).
- Introducing a JavaScript build step, bundler, package manifest, or DOM testing library.

## Further Notes

- Canonical domain terms (**Shelf**, **Book Source**, **Book Store**, **Download Queue**, **AI Assistant**, **Action Card**) are recorded in the project glossary.
