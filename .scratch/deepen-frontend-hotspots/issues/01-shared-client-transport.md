# 01: Introduce shared Client Transport module and wire it into the main app

**What to build:** A shared, zero-dependency Client Transport module that handles JSON requests, server-sent event (SSE) streaming, and centralized unauthorized session handling, wired into the main app shell and covered by behavioral Node tests.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Shared Client Transport module handles JSON requests with CSRF header, same-origin credentials, and structured error status/detail propagation
- [x] Client Transport parses chunked SSE streams into typed delta, completion, and error events and supports request cancellation via AbortSignal
- [x] Unauthorized responses invoke a single injected callback hook consistently across both JSON and SSE requests
- [x] Main app shell uses the shared Client Transport for JSON requests, keeping existing logout and auth-route exemptions intact
- [x] Behavioral Node tests verify JSON, SSE chunking/cancellation, and unauthorized handling against an injected fetch stub
- [x] CI syntax checks and offline shell precache include the new module, and all existing test suites pass

## Comments

- Implemented in `04bc8f1` (`web/js/client_transport.js`, `scripts/test_client_transport.mjs`), merged into `feat/deepen-frontend-hotspots` at `d6e3827`.
- Code-review fix pass (`bf75e59`, merged at `39fd616`) added the post-read abort check on non-SSE fallback responses and deduplicated `makeHttpError` / SSE line dispatching.
