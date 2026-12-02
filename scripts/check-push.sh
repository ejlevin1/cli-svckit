#!/usr/bin/env bash
# Re-checks every commit being pushed (catches commits that skipped the local hooks).
# Reads git's pre-push stdin lines: <lref> <lsha> <rref> <rsha>.
set -euo pipefail
z=0000000000000000000000000000000000000000
root="$(git rev-parse --show-toplevel)"
while read -r _lref lsha _rref rsha; do
  [[ "$lsha" == "$z" ]] && continue                       # branch delete
  if [[ "$rsha" == "$z" ]]; then range="$lsha --not --remotes"; else range="$rsha..$lsha"; fi
  "$root/scripts/check-public.sh" --range "$range"
done
