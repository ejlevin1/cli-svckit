#!/usr/bin/env bash
# One-time per clone: install the repo's lefthook hooks (lefthook.yml) for every commit and push.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
hp="$(git config --get core.hooksPath || true)"
if [[ "$hp" == ".githooks" ]]; then
  git config --unset core.hooksPath
  echo "unset core.hooksPath (was .githooks; lefthook replaces it)"
elif [[ -n "$hp" ]]; then
  echo "core.hooksPath is set to '$hp'; lefthook cannot install while it is set. Unset it yourself if intended." >&2
  exit 1
fi
if ! command -v lefthook >/dev/null; then
  echo "lefthook is missing: brew install lefthook   (or: uvx lefthook install)" >&2
  exit 1
fi
chmod +x scripts/check-public.sh scripts/check-push.sh
lefthook install
command -v gitleaks >/dev/null || echo "WARNING: gitleaks missing (brew install gitleaks); commits will be refused" >&2
p="${PUBLIC_CHECK_PATTERNS:-$HOME/.config/public-check/patterns}"
[[ -f "$p" ]] || echo "NOTE: add your personal patterns (names, domains, hostnames) to $p (never committed)" >&2
echo "hooks installed (lefthook)"
