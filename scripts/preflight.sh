#!/usr/bin/env bash
# preflight — fast local checks before every commit (seconds, not minutes).
# The full suite runs on the CI runner: that is the enforcement point.
# Replaces the retired local-ci.sh full gate (2026-11-27: the runner is
# the better oracle — isolated hardware, zero environmental false
# positives, faster feedback).
set -euo pipefail
cd "$(dirname "$0")/.."
# the production tree — the same three paths the CI ruff and
# pyright legs scan (tests.yml): a narrower local gate passes what CI fails
PROD="libzentsuite scripts plugins"

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
ok()   { printf '\033[32m OK  %s\033[0m\n' "$*"; }
bad()  { printf '\033[31mFAIL %s\033[0m\n' "$*"; exit 1; }

UV_BIN="$(command -v uv || true)"
[ -n "$UV_BIN" ] || UV_BIN="$HOME/.local/bin/uv"
[ -x "$UV_BIN" ] || { echo "no usable uv" >&2; exit 2; }

step "Ruff lint"
"$UV_BIN" run --frozen ruff check $PROD && ok "ruff check" || bad "ruff check"

step "Ruff format"
"$UV_BIN" run --frozen ruff format --check $PROD && ok "ruff format" || bad "ruff format"

step "Pyright ratchet"
# pyright exits 1 whenever it REPORTS errors — the ordinary red-gate
# case, not a crash — so its status must stay out of `set -e` and
# pipefail. The old capture (a pipeline into `tail -1`) let that status
# kill the script silently: a red gate printed neither the count nor
# the diagnostics, and could never have passed against a non-zero
# baseline. The whole report is kept so the gate explains itself.
PYRIGHT_REPORT="$("$UV_BIN" run --frozen pyright $PROD 2>&1)" && PYRIGHT_STATUS=0 || PYRIGHT_STATUS=$?
PYRIGHT_SUMMARY="$(tail -n 1 <<< "$PYRIGHT_REPORT")"
# strict match on pyright's whole summary line, singular or plural
# ("1 error, 0 warnings, 0 informations"): anything else is a crash or
# a malformed line, and must not read as a count.
summary_re='^([0-9]+) errors?, [0-9]+ warnings?, [0-9]+ informations?$'
if [[ "$PYRIGHT_SUMMARY" =~ $summary_re ]]; then
  PYRIGHT_ERRS="${BASH_REMATCH[1]}"
else
  echo "pyright produced no valid diagnostic summary (exit $PYRIGHT_STATUS): $PYRIGHT_SUMMARY" >&2
  bad "pyright failed (summary does not match 'N errors, N warnings, ...')"
fi
PYRIGHT_BASE=$(cat .github/pyright-baseline 2>/dev/null || echo 0)
echo "pyright: $PYRIGHT_ERRS (baseline: $PYRIGHT_BASE)"
if [ "$PYRIGHT_ERRS" -ne "$PYRIGHT_BASE" ]; then
  # the diagnostics themselves: a red gate never needs a second run to
  # say what failed (a report with no diagnostic lines is printed whole)
  grep -E ' - (error|warning): ' <<< "$PYRIGHT_REPORT" || sed '$d' <<< "$PYRIGHT_REPORT"
  bad "pyright: $PYRIGHT_BASE -> $PYRIGHT_ERRS"
fi
ok "pyright == baseline"

echo ""
echo "PREFLIGHT GREEN — the CI runner does the rest"
