#!/bin/bash
set -euo pipefail

# Wait here instead of blocking boot on network-online.target.
/usr/lib/systemd/systemd-networkd-wait-online \
    --any --operational-state=routable --timeout=0

# DNS readiness checks through networkd require elevated permissions.
until getent ahosts store.steampowered.com >/dev/null 2>&1; do
    sleep 2
done

# Only inspect mapped windows, including floating and XWayland windows.
find_window() {
    swaymsg -r -t get_tree | python3 -c '
import json
import sys

def windows(node):
    if node.get("app_id") or node.get("window_properties"):
        yield node
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        yield from windows(child)

for node in windows(json.load(sys.stdin)):
    title = (node.get("name") or "").casefold()
    app = (node.get("app_id") or (node.get("window_properties") or {}).get("class") or "").casefold()
    if sys.argv[1] == "steam":
        match = app == "steam" and title == "steam"
    else:
        match = title == "baldur\x27s gate 3" or title.startswith("baldur\x27s gate 3 (")
    if match:
        print(node["id"])
        break
' "$1"
}

wait_for_window() {
    local deadline=$((SECONDS + $2)) id
    while ((SECONDS < deadline)); do
        id=$(find_window "$1") || return 1
        if [[ -n "$id" ]]; then
            return 0
        fi
        sleep 1
    done
    printf 'start-steam: Timed out waiting for the %s window.\n' "$1" >&2
    return 1
}

steam "$@" &
wait_for_window steam 300
steam -applaunch 1086940 &
wait_for_window BG3 600

# Sway sends a normal window-close request; Steam and its helpers stay running.
# Look up the window again in case Steam recreated it during the launch.
steam_window=$(find_window steam)
if [[ -n "$steam_window" ]]; then
    swaymsg "[con_id=$steam_window] kill"
fi
