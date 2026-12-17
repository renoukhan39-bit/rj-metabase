#!/usr/bin/env bash
# Install standalone scanners in a private directory outside the checkout.
set -euo pipefail
cd "${1:?provide a tool directory}"
install_release() {
  local url=$1 hash=$2 binary=$3
  curl -fsSL --retry 3 --max-time 120 "$url" -o scanner.tar.gz
  printf '%s  scanner.tar.gz\n' "$hash" | sha256sum --check -
  tar xzf scanner.tar.gz "$binary"
}
install_release https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_amd64.tar.gz \
  8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8 actionlint
install_release https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz \
  551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb gitleaks
install_release https://github.com/lycheeverse/lychee/releases/download/lychee-v0.24.2/lychee-x86_64-unknown-linux-gnu.tar.gz \
  1f4e0ef7f6554a6ed33dd7ac144fb2e1bbed98598e7af973042fc5cd43951c9a lychee-x86_64-unknown-linux-gnu/lychee
mv lychee-x86_64-unknown-linux-gnu/lychee ./lychee
