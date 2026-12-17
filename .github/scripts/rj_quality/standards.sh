#!/usr/bin/env bash
# Run from the repository root on committed files. Limit tools to their own file types.
set -euo pipefail
base=$(git rev-parse --verify "${1:?provide the base revision}^{commit}")
gate=.github/scripts/rj_quality
python3 -B "$gate/guide.py"
git diff --check "$base" HEAD --
scratch=$(mktemp -d)
trap 'rm -f "$scratch/files"; rmdir "$scratch"' EXIT
git diff --no-ext-diff --no-textconv --no-renames --unified=0 "$base" HEAD -- |
  sed -n '/^+++ /d;s/^+//p' | (cd "$scratch" && gitleaks stdin --redact --no-banner)
git diff --no-renames --name-only -z --diff-filter=ACMT "$base" HEAD -- > "$scratch/files"
python=() workflows=() shell=() docs=false
while IFS= read -r -d '' path; do
  [[ ! -L "$path" ]] || { echo "Review symlinks before including them in the gate" >&2; exit 1; }
  case "$path" in
    .github/workflows/*.yml|.github/workflows/*.yaml) workflows+=("./$path") ;;
    *.py) python+=("./$path") ;;
    *.sh|bin/verify-standalone|bin/verify-rj-branding) shell+=("./$path") ;;
    docs/*) docs=true ;;
  esac
done < "$scratch/files"
if (( ${#workflows[@]} )); then actionlint "${workflows[@]}"; fi
for file in "${shell[@]}"; do
  bash -n "$file"
  shellcheck --severity=warning "$file"
done
if (( ${#python[@]} )); then
  ruff check --isolated --select E4,E7,E9,F,S102,S307,S506,S608,S324,S501,S602 "${python[@]}"
  ruff format --isolated --line-length 108 --check "${python[@]}"
fi
if "$docs"; then bash docs/util/check-links.sh; fi
python3 -B "$gate/dependencies.py" "$base"
