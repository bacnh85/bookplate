# Architecture Gotchas

Non-obvious cross-cutting couplings that affect refactors across HTTP, MCP, and domain modules.

## MCP invokes FastAPI handlers directly

`app/mcp_server.py` calls several route functions directly in-process (for example `put_book_meta`, `put_progress`, `get_reading_goals`, `set_reading_goals`, `list_read_logs`) without FastAPI dependency injection.

- Default `background_tasks: BackgroundTasks = None` on handlers that MCP calls directly so they remain callable without a FastAPI request context.
- Preserve existing response dict shapes asserted by `scripts/test_mcp.py` (for example `put_progress` returns `{"ok": True, "updated_at": ...}`; `put_book_meta` returns only `{"status", "rating"}` when only those fields are set).

## `app/services.py` imports FastAPI at module scope

`app/services.py` imports `fastapi.HTTPException` at top level, so transport-agnostic domain modules (such as `app/reading_activity.py` and `app/sources/*`) must not import `app.services`. Put shared pure helpers in the FastAPI-free domain module and re-export them from `app/services.py`. Enforced by `scripts/test_architecture.py`.

`app/services.py:migrate_and_trash_replaced_book` is a book-replacement migration helper (moving collections, annotations, vocab, metadata, and logs together) that writes `user_book_meta` and `reading_log` with distinct merge semantics (keeps existing non-empty fields and sums `reread_count`, vs. journal imports which overwrite non-`None` scalars and take `max(old, new)`).
