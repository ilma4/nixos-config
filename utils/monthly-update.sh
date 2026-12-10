#!/usr/bin/env bash
set -euo pipefail

# Check the launchd environment before any updater can write files.
for program in date cat mkdir mv jj nix git python3; do
  command -v "$program" >/dev/null || {
    echo "Required program is missing from PATH: $program" >&2
    exit 1
  }
done
python3 -c 'import ruamel.yaml' || {
  echo "ruamel.yaml is required by utils/update-immich.py" >&2
  exit 1
}
python3 -c 'import yaml' || {
  echo "PyYAML is required by utils/update-paperless.py" >&2
  exit 1
}

# Find the latest last-Sunday-at-05:00 deadline, using GNU date. A missed
# month is coalesced into the latest due update, not replayed individually.
now=$(date +%s)
month=$(date -d "@$now" +%Y-%m)
last_day=$(date -d "$month-01 +1 month -1 day" +%F)
weekday=$(date -d "$last_day" +%w)
last_sunday=$(date -d "$last_day -$weekday days" +%F)
deadline=$(date -d "$last_sunday 05:00:00" +%s)
if (( now < deadline )); then
  month=$(date -d "$month-01 -1 month" +%Y-%m)
fi

state_dir="$HOME/.local/state/nixos-config-monthly-update"
state_file="$state_dir/last-successful-month"
last_success=""
if [[ -f "$state_file" ]]; then
  last_success=$(cat "$state_file")
  if [[ ! "$last_success" =~ ^[0-9]{4}-(0[1-9]|1[0-2])$ ]]; then
    echo "Invalid monthly update state: $state_file" >&2
    exit 1
  fi
fi
if [[ "$last_success" == "$month" || "$last_success" > "$month" ]]; then
  exit 0
fi
mkdir -p "$state_dir"

cd "$HOME/.config/nixos-config"

original_commit=$(jj log -r @ --no-graph -T 'commit_id')
restore_bookmark="monthly-update-restore-$$"
jj bookmark create "$restore_bookmark" -r "$original_commit"

restore_original() {
  local rc=$?
  trap - EXIT
  if ! jj edit "$restore_bookmark"; then
    echo "Failed to restore original change; bookmark retained: $restore_bookmark" >&2
    exit 1
  fi
  jj bookmark delete "$restore_bookmark"
  # Only acknowledge success after every update and workspace restoration.
  # launchd serializes this agent; rename makes the persistent marker atomic.
  if (( rc == 0 )); then
    printf '%s\n' "$month" > "$state_file.tmp"
    mv -f "$state_file.tmp" "$state_file"
  fi
  exit "$rc"
}
trap restore_original EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Keep the bookmarked original intact, including when it is empty or a merge.
jj new "parents($restore_bookmark)"

nix flake update
jj commit -m "flake update" flake.lock
python3 utils/update-immich.py
python3 utils/update-paperless.py
