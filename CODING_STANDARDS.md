# Coding Standards

Review-time judgement calls for this repository. Mechanical checks (lint, JS syntax, tests) live in `scripts/check.sh` and `pyproject.toml`; domain vocabulary lives in `GLOSSARY.md`.

## Domain Error Boundaries

Translate driver and transport exceptions (`sqlite3.IntegrityError`, `httpx.HTTPError`, subprocess errors) into domain exceptions (`app.errors.*`: `NotFoundError`, `ForbiddenError`, `ValidationError`, `ConflictError`, `GoneError`, `UnavailableError`; or source/AI exceptions such as `SourceUnavailable`, `SourceConfigError`, `AIUnavailable`) inside the owning domain module. Helpers shared with Pydantic `@field_validator`s keep raising `ValueError` (preserving HTTP `422`) and are wrapped into `errors.ValidationError` inside domain entrypoints. Let the single global `@app.exception_handler(errors.DomainError)` in `app/main.py` translate `DomainError` subclasses to HTTP status codes; reserve explicit route-level translation for transport-specific exceptions outside `DomainError` (such as `KindleError -> 502`).

## Async Lock & State Consistency

Serialize destructive mutations (`patch`, `delete`) on pooled or cached state with the same lock held by in-flight async operations. When a workflow releases a lock between steps, re-read authoritative database state after re-acquiring the lock before mutating or continuing. The same applies whenever a DB connection is released across an `await`: re-read authoritative row and lock state on re-entry (raising `NotFoundError` if deleted concurrently), keep every multi-step disk+DB write inside one rollback scope, and run destructive cleanup of superseded files (such as replaced cover extensions) only after the DB transaction commits. On the frontend, deduplicate concurrent in-flight flushes and guard async completion or error handlers against superseded state (`pending === sent`) so stale responses never clobber newer queued updates, and roll back earlier writes when a multi-entry client `CacheStorage` operation partially fails so cached lists never advertise incomplete entries.

## Transport-Edge Side Effects

Keep domain modules free of `fastapi.BackgroundTasks` and HTTP clients; return structured side-effect payloads (such as `ScrobblePayload`) and schedule them after transaction commit at the HTTP edge. Centralize repeated post-commit dispatch in one shared router helper (e.g. `journal_router.schedule_scrobble`) rather than duplicating `background_tasks.add_task(...)` blocks across handlers.

## Validation Parity Across Transport Adapters

When removing HTTP Pydantic request models so MCP or other callers invoke domain functions directly, enforce every input bound (`max_length`, numeric range, finiteness, format) inside the domain module before expensive work (hashing, I/O, DB writes) rather than relying on FastAPI request validation.

## Seam-Level Testing

Exercise behavior through public interfaces and injected seams (transport adapters, fake `BookSource` registrations, `httpx.MockTransport`, temporary SQLite databases) instead of monkeypatching private module internals. Patching a public sibling-router function (e.g. `journal_router.scrobble_to_hardcover`) is acceptable only when verifying background-task scheduling at the HTTP edge. When extracting behavior into a behaviorally tested module, delete superseded source-grep assertions in `scripts/test_*_ui.mjs` and `scripts/test_frontend.py` rather than preserving pass-through aliases or relocating internal-syntax greps onto the new module.

## Sync & External-Write Idempotency

Paginated sync endpoints must advance per-item checkpoints or exclude emitted items across continuation pages so repeated pages cannot loop on unchanged timestamps. Outbound external-service writes (scrobbles, retries) must record or deduplicate synced child rows so repeated updates remain idempotent.

## Cross-Surface Contract Parity

When a change alters URL shapes, cache keys, or path validation across boundaries (HTML markup, inline `<style>`, JS imports, service worker precache/allowlist, and backend routers), verify every producer and consumer agrees on the exact URL and path constraints rather than checking each surface in isolation. When adding a projected shelf field (e.g. `direct_shared`) or a soft-delete invariant (e.g. Trash preserving memberships), audit every sibling listing query and orphan pruner together.
