#!/usr/bin/env bash
# Run inside with-postgres.sh from the repository root.
set -euo pipefail
base=${1:?Provide a baseline Git revision}
bash .github/scripts/rj_quality/coverage.sh services/bi-as-code
report=$(mktemp)
trap 'rm -f "$report"' EXIT
result=0
python3 -B services/bi-as-code/schema_gate.py ci --base "$base" >"$report" || result=$?
if [[ $result == 2 ]]; then exit 2; fi
# Do not interpolate contributor-supplied labels or SQL in workflow commands.
jq -e '
  .event == "com.strataiq.r37.bi_schema_gate.v1" and
  (.workspaces | length > 0) and
  all(.workspaces[]; .workspace | test("^[a-z][a-z0-9_]{0,62}$")) and
  all(.workspaces[]; (.passed | length) > 0 and (.failed | length) == 0)
' "$report" >/dev/null || result=1
cat "$report"
if [[ $result != 0 && ${GITHUB_ACTIONS:-} == true ]]; then
  # Keep a bounded diagnostic on the check alongside the full summary.
  jq -r '[.workspaces[] | .workspace as $w | .failed[] |
      select(($w | test("^[a-z][a-z0-9_]{0,62}$")) and (.card | type == "number")
        and (.reason | test("^[a-z_]+$"))) |
      "::error::Broken BI card \\(.card) in \\($w) (\\(.reason))"][:5][]' "$report"
fi
if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then
  {
    echo '### BI schema verification'
    jq -r '"Compared `\(.base)` with `\(.revision)`.", "",
       "| Workspace | Card ID | Decision |",
       "| --- | ---: | --- |",
       (.workspaces[] | .workspace as $w |
        (.passed[] | "| \($w) | \(.card) | \(.method) |"),
        (.failed[] | "| \($w) | \(.card) | Failed · \(.reason) |"))' "$report"
  } >>"$GITHUB_STEP_SUMMARY"
fi
exit "$result"
