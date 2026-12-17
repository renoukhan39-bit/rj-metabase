#!/usr/bin/env bash
# Reuse the production build's generated sources and frozen dependencies.
set -euo pipefail
base=$(git rev-parse --verify "${1:?provide the base revision}^{commit}")
files=$(mktemp)
trap 'rm -f "$files"' EXIT
git diff --name-only -z --no-renames --diff-filter=ACMT "$base" HEAD -- > "$files"
frontend=() backend=()
while IFS= read -r -d '' file; do
  case "$file" in
    *.js|*.ts|*.tsx|*.jsx|*.cjs|*.mjs|*.mts|*.cts) frontend+=("./$file") ;;
    *.clj|*.cljs|*.cljc) backend+=("./$file") ;;
  esac
done < "$files"
run() {
  docker run --rm -v "$PWD/test:/app/test:ro" -v "$PWD/test_modules:/app/test_modules:ro" rj-quality:build "$@"
}
if (( ${#frontend[@]} )); then
  run node frontend/lint/scripts/run-oxlint.mjs "${frontend[@]}"
  run node_modules/.bin/oxfmt --check "${frontend[@]}"
fi
if (( ${#backend[@]} )); then
  run clojure -M:kondo --lint "${backend[@]}" --fail-level warning
  run ./bin/mage cljfmt-files -c "${backend[@]}"
fi
run bun bin/verify-doc-links/verify-doc-links.ts
run clojure -M bin/verify-standalone.clj
