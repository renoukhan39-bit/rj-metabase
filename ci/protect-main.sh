#!/usr/bin/env bash
set -euo pipefail
REPO="${1:-renoukhan39-bit/rj-metabase}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "Applying main branch protection ruleset to ${REPO}..."
gh api --method POST "repos/${REPO}/rulesets" --input "${SCRIPT_DIR}/main-rules.json"
echo "Branch protection ruleset applied."
