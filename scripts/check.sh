#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

LINT_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --lint-only) LINT_ONLY=1 ;;
    *)
      echo "usage: $0 [--lint-only]" >&2
      exit 2
      ;;
  esac
done

VENV_DIR="$ROOT/.venv"
if [[ ! -d "$VENV_DIR" ]]; then
  # Resolve shared .venv for linked git worktrees (supports sandboxed runs without git config access).
  GIT_COMMON_DIR="$(GIT_CONFIG_GLOBAL=/dev/null git -C "$ROOT" rev-parse --git-common-dir 2>/dev/null || true)"
  if [[ -z "$GIT_COMMON_DIR" && -f "$ROOT/.git" ]]; then
    GITDIR_LINE="$(head -n1 "$ROOT/.git")"
    GITDIR_PATH="${GITDIR_LINE#gitdir: }"
    if [[ "$GITDIR_PATH" == */worktrees/* ]]; then
      GIT_COMMON_DIR="${GITDIR_PATH%/worktrees/*}"
    fi
  fi
  if [[ -n "$GIT_COMMON_DIR" ]]; then
    COMMON_VENV="$(cd "$ROOT" && cd "$GIT_COMMON_DIR/.." && pwd)/.venv"
    if [[ -d "$COMMON_VENV" ]]; then
      VENV_DIR="$COMMON_VENV"
    fi
  fi
fi

if [[ -x "$VENV_DIR/bin/python" ]]; then
  PYTHON="$VENV_DIR/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON="$(command -v python3)"
else
  PYTHON="$(command -v python)"
fi

if [[ -x "$VENV_DIR/bin/ruff" ]]; then
  RUFF="$VENV_DIR/bin/ruff"
elif command -v ruff >/dev/null 2>&1; then
  RUFF="$(command -v ruff)"
else
  echo "ruff not found — install dev dependencies with: pip install -r requirements-dev.txt" >&2
  exit 1
fi

echo "==> ruff check"
"$RUFF" check app/ scripts/

echo "==> node --check"
node --check web/reader.js web/app.js web/sw.js web/js/*.js web/foliate-js/*.js

if [[ "$LINT_ONLY" -eq 1 ]]; then
  exit 0
fi

echo "==> Node UI tests"
for f in scripts/test_*.mjs; do
  node "$f"
done

JOBS="${CHECK_JOBS:-4}"
echo "==> Python test suites (jobs=${JOBS})"
"$PYTHON" - "$JOBS" <<'PY'
import concurrent.futures
import glob
import subprocess
import sys

jobs = max(1, int(sys.argv[1]))
scripts = sorted(glob.glob("scripts/test_*.py"))
if not scripts:
    sys.exit("No scripts/test_*.py files found")


def run_one(path: str) -> tuple[str, int, str]:
    proc = subprocess.run(
        [sys.executable, path],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return path, proc.returncode, proc.stdout


failed: list[tuple[str, int, str]] = []
with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
    for path, rc, out in pool.map(run_one, scripts):
        status = "PASS" if rc == 0 else "FAIL"
        print(f"  [{status}] {path}")
        if rc != 0:
            failed.append((path, rc, out))

if failed:
    for path, rc, out in failed:
        print(f"\n--- {path} (exit {rc}) ---\n{out}", file=sys.stderr)
    sys.exit(1)

print(f"All {len(scripts)} Python test suites passed.")
PY
