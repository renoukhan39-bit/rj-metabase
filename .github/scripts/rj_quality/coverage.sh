#!/usr/bin/env bash
# Measure production Python modules, excluding separately executed live harnesses.
set -euo pipefail
suite=${1:?Pass a registered Python suite directory}
case "$suite" in
  .github/scripts/rj_quality) minimum=76 ;;
  services/bi-as-code) minimum=85 ;;
  deploy/workspaces) minimum=77 ;;
  services/rj-billing) minimum=89 ;;
  services/briefings) minimum=87 ;;
  services/data-sync) minimum=90 ;;
  *) echo "Register a measured coverage floor for $suite" >&2; exit 1 ;;
esac
data=$(mktemp -d)
trap 'rm -f "$data/.coverage"; rmdir "$data"' EXIT
export COVERAGE_FILE="$data/.coverage"
python3 -B -m coverage run --source="$suite" \
  --omit='*/test_*.py,*/live.py,*/postgres_live.py,*/browser.py,*/smoke.py' \
  .github/scripts/rj_quality/checks.py python "$suite"
python3 -B -m coverage report --precision=2 --fail-under="$minimum"
