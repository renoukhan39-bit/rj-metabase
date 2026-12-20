#!/usr/bin/env bash
set -euo pipefail
REPO="${1:-renoukhan39-bit/rj-metabase}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "Publishing standing governance comment to Issue #28 on ${REPO}..."
gh issue comment 28 --repo "${REPO}" --body-file "${SCRIPT_DIR}/standing-guide-issue.md"
echo "Standing governance update posted."
