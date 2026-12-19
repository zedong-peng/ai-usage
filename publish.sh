#!/usr/bin/env bash
# Counts this machine's agent usage with collect.py, and that of the machines listed in
# ~/.config/ai-usage/remotes over ssh, then pushes whichever files changed.
set -euo pipefail
cd "$(dirname "$0")"
git pull -q --rebase --autostash
python3 collect.py "$@" >/dev/null
# One line per machine: <name> <ssh target> [python]. A machine that does not answer is skipped;
# the next run that reaches it rescans from its last counted day, so no day is lost.
remotes=${XDG_CONFIG_HOME:-$HOME/.config}/ai-usage/remotes
if [ -f "$remotes" ]; then
  while read -r name target python; do
    case "$name" in ''|'#'*) continue ;; esac
    python3 collect.py --remote "$target" --name "$name" --python "${python:-python3}" </dev/null >/dev/null \
      || echo "$name: not reached, skipped" >&2
  done < "$remotes"
fi
git add site/data/hosts
git diff --cached --quiet || git commit -qm "data: usage $(date +%F)"
# A commit an earlier run could not push goes out with this one.
if [ -z "$(git log --oneline @{upstream}..)" ]; then echo "no change"; exit 0; fi
# Another machine may have pushed its own file meanwhile; the files never overlap.
for _ in 1 2 3; do
  if git pull -q --rebase --autostash && git push -q; then echo "pushed"; exit 0; fi
  sleep 5
done
echo "push failed" >&2; exit 1
