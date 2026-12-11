#!/usr/bin/env bash
set -euo pipefail

if [[ -n "${DELIVERY_KEY:-}" ]]; then
  [[ "$DELIVERY_KEY" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}-(06|0830|1330)$ ]]
  inputs=("control/report_deliveries/$DELIVERY_KEY.json")
else
  change_list=$(mktemp)
  trap 'rm -f "$change_list"' EXIT
  git diff --name-only --diff-filter=AM -z "$BEFORE_SHA" "$EVENT_SHA" -- control/report_deliveries/ > "$change_list"
  mapfile -d '' -t inputs < "$change_list"
fi

if (( ${#inputs[@]} == 0 )); then
  exit 0
fi

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
staging=$(mktemp -d)
trap 'rm -rf "$staging"; if [[ -n "${change_list:-}" ]]; then rm -f "$change_list"; fi' EXIT

for input in "${inputs[@]}"; do
  [[ "$input" =~ ^control/report_deliveries/[0-9]{4}-[0-9]{2}-[0-9]{2}-(06|0830|1330)\.json$ ]]
  inbox="$staging/${input##*/}"
  git show "$EVENT_SHA:$input" > "$inbox"
  published=false
  for attempt in 1 2 3 4 5; do
    git fetch --no-tags origin main
    git switch --detach origin/main
    output=$(python3 scripts/record_delivered_report.py --inbox "$inbox")
    audit=$(python3 scripts/verify_delivered_report.py --inbox "$inbox" --archive "$output")
    git add -- "$output" "$audit"
    if git diff --cached --quiet; then
      published=true
      break
    fi
    git commit -m "Archive delivered USDJPY report" -- "$output" "$audit"
    if git push origin HEAD:main; then
      published=true
      break
    fi
    git reset --hard origin/main
    sleep "$attempt"
  done
  if [[ "$published" == false ]]; then
    echo "::error::Could not publish ${input##*/}"
    exit 1
  fi
done
