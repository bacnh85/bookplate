# Coding Standards

Review-time judgement calls for this repository. Mechanical checks (lint, JS syntax, tests) live in `scripts/check.sh` and `pyproject.toml`; domain vocabulary lives in `GLOSSARY.md`.

## Domain Error Boundaries

Translate driver and transport exceptions (`sqlite3.IntegrityError`, `httpx.HTTPError`, subprocess errors) into domain exceptions (`ValueError`, `SourceUnavailable`, `SourceConfigError`, `AIUnavailable`) inside the owning domain module (`app/sources/*`, `app/ai.py`, etc.). Route handlers in `app/main.py` and `app/routers/*` map domain exceptions to HTTP status codes rather than catching raw database or HTTP client exceptions.

## Async Lock & State Consistency

Serialize destructive mutations (`patch`, `delete`) on pooled or cached state with the same lock held by in-flight async operations. When a workflow releases a lock between steps, re-read authoritative database state after re-acquiring the lock before mutating or continuing.

## Seam-Level Testing

Exercise behavior through public interfaces and injected seams (transport adapters, fake `BookSource` registrations, `httpx.MockTransport`, temporary SQLite databases) instead of monkeypatching private module internals.
