#!/usr/bin/env bash
# Make build failures diagnosable without copying arbitrary Docker output into annotations.
set -euo pipefail
log=$(mktemp)
trap 'rm -f "$log"' EXIT
for attempt in 1 2; do
  if docker build --progress=plain -f Dockerfile.local "$@" . 2>&1 | tee "$log"; then
    exit 0
  fi
  phase=unknown
  if grep -Eq '^ *[[:digit:]]+ *\| *>>> RUN clojure -X:deps prep' "$log"; then
    phase=classpath
  elif grep -Eq '^ *[[:digit:]]+ *\| *>>> RUN .*/bin/build.sh' "$log"; then
    phase=application
  elif grep -Eq '^ *[[:digit:]]+ *\| *>>> RUN bun install' "$log"; then
    phase=frontend
  fi
  # Only retry a failed transport. Compilation, tests and deterministic errors
  # must fail on the first attempt. Never echo URLs, environment or response bodies.
  if [[ $attempt == 1 ]] && grep -Eiq '(failed to (fetch|download)|could not transfer artifact|status code:|curl: \(22\)|unexpected status|response status).*(429|502|503|504|connection reset|timed out)' "$log"; then
    echo "::warning::Transient artifact download failure in $phase. Retrying once."
    sleep 20
  else
    echo "::error::Production image build failed in $phase on attempt $attempt"
    exit 1
  fi
done
