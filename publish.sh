#!/usr/bin/env bash
# Counts this machine's agent usage with collect.py, then pushes its file if it changed.
set -euo pipefail
cd "$(dirname "$0")"
git pull -q --rebase --autostash
file=$(python3 collect.py "$@")
git add "$file"
if git diff --cached --quiet; then echo "no change"; exit 0; fi
git commit -qm "data: $(basename "$file" .json) $(date +%F)"
# Another machine may have pushed its own file meanwhile; the files never overlap.
for _ in 1 2 3; do
  if git pull -q --rebase --autostash && git push -q; then echo "pushed"; exit 0; fi
  sleep 5
done
echo "push failed" >&2; exit 1
