# Architecture Gotchas

Non-obvious cross-cutting couplings across HTTP routes, MCP tools, domain modules, and offline tests.

## MCP calls domain modules directly (zero lazy route imports)

All tools in `app/mcp_server.py` call transport-agnostic domain modules (`library`, `collections`, `sharing`, `ingestion`, `download_queue`, `kindle`, `notebook`, `reading_activity`, `services`) directly without lazy imports or FastAPI route invocation.

- Preserve existing response dict shapes asserted by `scripts/test_mcp.py` (for example `update_reading_progress` returns `{"ok": True, "updated_at": ...}`; `update_book_journal` returns only `{"status", "rating"}` when only those fields are set).
- Enforced mechanically by `scripts/test_architecture.py` (zero `_lazy`/`_lazy_mod` definitions or calls in `app/mcp_server.py`).

## Pure domain import boundaries

All `app/*.py` and `app/sources/*.py` modules (auto-discovered by `scripts/test_architecture.py` excluding the explicit transport-edge allowlist) have zero direct or transitive `fastapi`, `starlette`, `app.routers`, or `app.auth` imports.

- `app/auth.py` imports FastAPI at top level, so pure domain modules use `services.hash_password` / `services.verify_password` instead of importing `app.auth`.
- Sideways imports between sibling `app/routers/*` modules are disallowed except explicit shared transport-edge helpers (e.g. `journal_router.schedule_scrobble`); shared domain logic lives in a domain module below both routers.
- API token hash lookups go through `auth.resolve_api_token(...)` rather than duplicating `api_tokens` SQL queries.
- Cross-module access to `_`-prefixed private symbols inside `app/` is guarded mechanically by `scripts/test_architecture.py` (prefer public APIs such as `webfetch.fetch_bytes`).
- Enforced mechanically by `scripts/test_architecture.py`.

## Book-replacement merge semantics

`app/ingestion.py:migrate_and_trash_replaced_book` moves collections, annotations, vocab, metadata, and logs together with distinct merge semantics (keeps existing non-empty fields and sums `reread_count`, vs. journal imports which overwrite non-`None` scalars and take `max(old, new)`).

## Offline direct-call tests bypass FastAPI exception handlers

Any `scripts/test_*.py` calling FastAPI route functions directly in Python without `TestClient` bypasses `@app.exception_handler(errors.DomainError)`. When migrating a route to raise `app.errors.*`, grep `scripts/test_*.py` for direct calls to that handler and update `assertRaises(HTTPException)` assertions to the corresponding `errors.*` exception (`TestClient` suites pass automatically).

## Dynamic asset delivery & SW shell

`app/assets.py:_render_sw()` dynamically appends every `web/js/*.js` helper into `web/sw.js`'s `SHELL` array and stamps ES imports transitively at serve time. Adding a new `web/js/*.js` module requires no manual edit to `web/sw.js` `SHELL`.

## Ingestion, Cover Proxy, and Test Couplings

- `LibGenSource.fetch_cover` intentionally rejects non-mirror origins (`is_mirror_url`) to prevent open-proxy abuse on `/api/sources/libgen/cover`; callers handling arbitrary cover URLs (such as `_run_job`) must fall back to `ingestion.default_cover_fetcher` only for non-mirror hosts.
- `metadata.build_metadata` mixes sync CPU/ZIP/PDF work with async network I/O and must run off the serving event loop (`asyncio.to_thread(lambda: asyncio.run(...))`, asserted by `scripts/test_ai.py`).
- `app/main.py` keeps module-level `MAX_UPLOAD_BYTES` for HTTP streaming enforcement (patched by `scripts/test_security.py`).

## Mechanical test contracts

- `scripts/test_reading_activity.py` forbids `app/reading_activity.py` from importing `app.services`.
- `scripts/test_frontend.py` enforces 1:1 `put`/`get` key pairing in `web/reader.js`, forbids eager `<link rel="preload">` of `Literata-VF-viet.woff2`, and requires every `@mcp.tool()` name to appear as `<code>tool_name</code>` in `web/docs.html`.
- `scripts/test_frontend_architecture.mjs` enforces zero native `alert`/`prompt`/`confirm`, single `"bookplate-api-v1"` owner (`web/js/offline_book_cache.js`), zero raw `fetch()` outside transport/offline-cache adapters, guarded `localStorage`, and Node-importable relative `./` imports in `web/js/*.js`.

## Sandboxed git and searches in linked worktrees

- For targeted test runs in linked worktrees (which lack their own `.venv`), use `bash scripts/check.sh --only <test-file> [...]` (resolves the shared `.venv`).
- Repo `.git/config` already carries author identity. Prefix git commands with `GIT_CONFIG_GLOBAL=/dev/null` to avoid sandbox errors reading `~/.gitconfig`.
- Git write operations in linked worktrees (`worktree add/remove`, `commit`, `merge`, `branch`) lock files under `<main-repo>/.git/worktrees/` and `.git/refs/`; keep them isolated from build/test chains since they require `BypassSandbox: true`.
- Prefer `/usr/bin/grep -rn` over `rg` inside the sandbox.
- When cleaning up ticket branches merged into an integration branch while `HEAD` stays on `main`, `git branch -d` checks reachability from `HEAD`. Verify with `GIT_CONFIG_GLOBAL=/dev/null git merge-base --is-ancestor <ticket-branch> <integration-branch>` (or `git branch --merged <integration-branch>`) first, then delete with `git branch -D <ticket-branch>`.

## Local Live Testing & Release CI

- `./data/` holds a personal library (`ebook.db`, `books/`, `covers/`, `serve.pid`); always isolate live local servers and `scripts/selftest.py` with `BOOKPLATE_DATA_DIR=$(mktemp -d)` or use `bash scripts/check.sh --e2e` / `bash scripts/check.sh --browser`. Note: `--e2e` and `--browser` require `BypassSandbox: true` (loopback port binding / headless Chrome); `scripts/check.sh`, `--lint-only`, and `--only` run sandboxed.
- `.github/workflows/docker.yml` publishes `:latest` only on `main` pushes and semver tags (`:X.Y.Z`, `:X.Y`) only on `v*` tag pushes; wait for both CI runs to succeed before pulling `:latest` in prod.
- Monitor CI runs with `gh run watch <id> --exit-status --compact --interval 15` (avoids verbose 3s TUI redraw dumps).
- Prod deploys from `/Volumes/Dev/homelab/homelab-playbook` via `ansible-playbook playbooks/services/__all/bookplate/playbook.yml` (host `cloud`, pulls `ghcr.io/bacnh85/bookplate:latest`, restarts `bookplate`); verify with `curl -fsS http://172.30.55.26:8480/api/health` and avoid `{{...}}` Go templates inside `ansible -m shell -a` (Jinja2 expands them).
- For ad-hoc live API probing against a running server, fetch `GET /openapi.json` once to inspect exact route paths and request schemas.
