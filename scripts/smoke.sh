#!/usr/bin/env bash
# The nightly smoke run: does north still work with the real things around it?
#
# Runs the live tests (tests/live) against the installed `claude` and `codex`, a real
# model and your own Chrome. They spend a little of the plan. These things change with
# no commit in north - an agent update, an account out of credit, a web page - and no
# test with a fake can see that.
#
# It does not run lint or the suite. CI runs both on every pull request. Run here too,
# the suite failed the same 25 tests every night from Nov 28 for a cause in the check
# itself, and the one real problem (an account out of credit) was lost among them.
#
# The output goes to one dated report; the last line of the report is the verdict.
# A failure raises a macOS notification, so a broken night is not found a week later.
#
#   scripts/smoke.sh
#
# Scheduled by scripts/install_smoke_schedule.sh. Exit code: 0 passed, 1 a stage failed.

set -u

repo="$(cd "$(dirname "$0")/.." && pwd)"
reports="${NORTH_HOME:-$HOME/.north}/smoke"
# The nightly check names the report, so it can read the results beside it.
report="${SMOKE_REPORT:-$reports/$(date +%Y-%m-%d_%H%M).log}"
mkdir -p "$(dirname "$report")"
python="$repo/.venv/bin/python"
failed=()

# A pytest stage's results as JUnit XML beside the report: each failure with its
# error, which the nightly check groups into the causes it reports.
junit() {
    echo "${report%.log}.${1// /-}.xml"
}

cd "$repo" || exit 1

stage() {
    local name="$1"
    shift
    {
        echo "=== $name ($(date +%H:%M:%S))"
        "$@"
    } >>"$report" 2>&1
    local status=$?
    echo "--- $name: $([ $status -eq 0 ] && echo passed || echo FAILED)" >>"$report"
    [ $status -eq 0 ] || failed+=("$name")
}

echo "north smoke run $(date '+%Y-%m-%d %H:%M') at $(git rev-parse --short HEAD) on $(git branch --show-current)" >"$report"
git status --short >>"$report"

# The nightly check sets an agent's variable to 0 when the agent cannot take a run tonight.
stage "live coding agents" env NORTH_LIVE_CLAUDE="${NORTH_LIVE_CLAUDE:-1}" NORTH_LIVE_CODEX="${NORTH_LIVE_CODEX:-1}" \
    "$python" -m pytest tests/live -q --tb=short -p no:cacheprovider --junitxml "$(junit "live coding agents")"

if [ ${#failed[@]} -eq 0 ]; then
    echo "VERDICT: passed" >>"$report"
    echo "smoke passed: $report"
    exit 0
fi

summary="failed: ${failed[*]}"
echo "VERDICT: $summary" >>"$report"
echo "smoke $summary - $report"
if command -v osascript >/dev/null; then
    osascript -e "display notification \"$summary. Report: $(basename "$report")\" with title \"north smoke run\"" || true
fi
exit 1
