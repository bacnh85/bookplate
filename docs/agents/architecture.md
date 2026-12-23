# Architecture Gotchas

Non-obvious cross-cutting couplings across HTTP routes, MCP tools, domain modules, and offline tests.

## MCP invokes FastAPI handlers directly (remaining out-of-scope tools)

`app/mcp_server.py` still calls a few out-of-scope route functions directly in-process (for example `put_book_meta`, `put_progress`, `get_reading_goals`, `set_reading_goals`, `list_read_logs`) without FastAPI dependency injection.

- Default `background_tasks: BackgroundTasks = None` on handlers that MCP calls directly so they remain callable without a FastAPI request context.
- Preserve existing response dict shapes asserted by `scripts/test_mcp.py` (for example `put_progress` returns `{"ok": True, "updated_at": ...}`; `put_book_meta` returns only `{"status", "rating"}` when only those fields are set).

## Pure domain import boundaries

`app/errors.py`, `app/services.py`, `app/library.py`, `app/collections.py`, `app/sharing.py`, `app/download_queue.py`, `app/kindle.py`, `app/reading_activity.py`, and `app/sources/*` have zero direct or transitive `fastapi`, `starlette`, `app.routers`, or `app.auth` imports.

- `app/auth.py` imports FastAPI at top level, so pure domain modules use `services.hash_password` / `services.verify_password` instead of importing `app.auth`.
- Sideways imports between sibling `app/routers/*` modules are disallowed except explicit shared transport-edge helpers (e.g. `journal_router.schedule_scrobble`); shared domain logic lives in a domain module below both routers.
- API token hash lookups go through `auth.resolve_api_token(...)` rather than duplicating `api_tokens` SQL queries.
- Enforced mechanically by `scripts/test_architecture.py`.

## Book-replacement merge semantics

`app/services.py:migrate_and_trash_replaced_book` moves collections, annotations, vocab, metadata, and logs together with distinct merge semantics (keeps existing non-empty fields and sums `reread_count`, vs. journal imports which overwrite non-`None` scalars and take `max(old, new)`).

## Offline direct-call tests bypass FastAPI exception handlers

Older offline suites (`scripts/test_admin.py`, `scripts/test_ai.py`, `scripts/test_collections.py`, `scripts/test_libgen.py`, `scripts/test_phase3.py`, `scripts/test_tokens.py`, `scripts/test_zlibrary.py`) call FastAPI route functions directly in Python without `TestClient`, so they bypass `@app.exception_handler(errors.DomainError)`. Migrating a route to raise `app.errors.*` requires updating direct-call `assertRaises(HTTPException)` assertions in those suites (while `TestClient` suites pass automatically).

## Dynamic asset delivery & SW shell

`app/assets.py:_render_sw()` dynamically appends every `web/js/*.js` helper into `web/sw.js`'s `SHELL` array and stamps ES imports transitively at serve time. Adding a new `web/js/*.js` module requires no manual edit to `web/sw.js` `SHELL`.

## Sandboxed git in linked worktrees

Repo `.git/config` already carries author identity. Prefix read-only git commands with `GIT_CONFIG_GLOBAL=/dev/null` to avoid sandbox errors when reading `~/.gitconfig`.

- Git write operations in linked worktrees (`worktree add/remove`, `commit`, `merge`, `branch`) lock files under `<main-repo>/.git/worktrees/` and `.git/refs/` (which may require running outside the sandbox).
- When cleaning up ticket branches merged into an integration branch while `HEAD` stays on `main`, `git branch -d` checks reachability from `HEAD`. Verify `GIT_CONFIG_GLOBAL=/dev/null git merge-base --is-ancestor <ticket-branch> <integration-branch>` first, then delete with `git branch -D <ticket-branch>`.
