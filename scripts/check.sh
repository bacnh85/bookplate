#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

LINT_ONLY=0
RUN_E2E=0
RUN_BROWSER=0
ONLY_FILES=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --lint-only)
      LINT_ONLY=1
      shift
      ;;
    --e2e)
      RUN_E2E=1
      shift
      ;;
    --browser)
      RUN_BROWSER=1
      shift
      ;;
    --only)
      shift
      if [[ $# -eq 0 ]]; then
        echo "usage: $0 [--lint-only|--e2e|--browser|--only <test-file> ...]" >&2
        exit 2
      fi
      while [[ $# -gt 0 && "$1" != --* ]]; do
        ONLY_FILES+=("$1")
        shift
      done
      ;;
    *)
      echo "usage: $0 [--lint-only|--e2e|--browser|--only <test-file> ...]" >&2
      exit 2
      ;;
  esac
done

MODE_COUNT=$(( LINT_ONLY + RUN_E2E + RUN_BROWSER ))
if [[ "$MODE_COUNT" -gt 1 || ( "$MODE_COUNT" -gt 0 && "${#ONLY_FILES[@]}" -gt 0 ) ]]; then
  echo "usage: $0 [--lint-only|--e2e|--browser|--only <test-file> ...]" >&2
  exit 2
fi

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

if [[ "$RUN_E2E" -eq 1 ]]; then
  PORT="$("$PYTHON" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
  TMP_DATA="$(mktemp -d -t bookplate-e2e.XXXXXX)"
  ADMIN_PASS="check-e2e-pass"
  SRV_LOG="$TMP_DATA/server.log"
  cleanup_e2e() {
    if [[ -n "${SRV_PID:-}" ]]; then
      kill "$SRV_PID" 2>/dev/null || true
      wait "$SRV_PID" 2>/dev/null || true
    fi
    rm -rf "$TMP_DATA"
  }
  trap cleanup_e2e EXIT
  BOOKPLATE_DATA_DIR="$TMP_DATA" BOOKPLATE_ADMIN_USER=admin BOOKPLATE_ADMIN_PASS="$ADMIN_PASS" \
    "$PYTHON" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" >"$SRV_LOG" 2>&1 &
  SRV_PID=$!
  READY=0
  for _ in $(seq 1 40); do
    if "$PYTHON" -c "import httpx, sys; r = httpx.get('http://127.0.0.1:$PORT/api/health', timeout=2); sys.exit(0 if r.status_code == 200 else 1)" 2>/dev/null; then
      READY=1
      break
    fi
    sleep 0.5
  done
  if [[ "$READY" -ne 1 ]]; then
    cat "$SRV_LOG" >&2 || true
    echo "server failed to start on 127.0.0.1:$PORT" >&2
    exit 1
  fi
  BOOKPLATE_DATA_DIR="$TMP_DATA" SELFTEST_ADMIN_USER=admin SELFTEST_ADMIN_PASS="$ADMIN_PASS" \
    "$PYTHON" scripts/selftest.py "http://127.0.0.1:$PORT"
  exit $?
fi

if [[ "$RUN_BROWSER" -eq 1 ]]; then
  exec "$PYTHON" scripts/smoke_browser.py
fi

if [[ "${#ONLY_FILES[@]}" -gt 0 ]]; then
  for f in "${ONLY_FILES[@]}"; do
    if [[ ! -f "$f" ]]; then
      echo "test file not found: $f" >&2
      exit 2
    fi
    case "$f" in
      *.py) "$PYTHON" "$f" ;;
      *.mjs) node "$f" ;;
      *)
        echo "unsupported test file extension: $f (expected .py or .mjs)" >&2
        exit 2
        ;;
    esac
  done
  exit 0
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
