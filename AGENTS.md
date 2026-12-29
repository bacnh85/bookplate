## Agent skills

### Issue tracker

Issues and specs are tracked as local markdown files under `.scratch/<feature>/`. See `docs/agents/issue-tracker.md`.

### Triage labels

Uses the five default triage role strings (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root). See `docs/agents/domain.md`.

### Architecture

Non-obvious cross-cutting couplings (MCP direct handler calls, domain import boundaries, dynamic SW asset injection, direct-call offline tests, linked-worktree Python/git, live testing, release/prod deploy): see `docs/agents/architecture.md`.

## Layout

- `app/` (FastAPI backend), `web/` (vanilla ESM frontend; skip `web/foliate-js/vendor/` when searching), `scripts/` (tests & tooling).

## Verification

- Tests live in `scripts/test_*.py` and `scripts/test_*.mjs` (e2e in `scripts/selftest.py`) and run under `.venv/bin/python`.
- Run `scripts/check.sh` for lint, JS syntax, and unit suites (`--lint-only` for fast lint + syntax; `--only <test-file>` for targeted `.py`/`.mjs` runs; `--e2e` for isolated `selftest.py`; `--browser` for headless Chrome smoke checks).
