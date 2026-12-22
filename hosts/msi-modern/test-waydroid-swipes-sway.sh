#!/usr/bin/env bash
# Integration test for waydroid-evolution-swipes.py in a throwaway headless
# Sway session. The current session is only read (a get_tree snapshot before
# and after); all focus changes happen in the test session, which uses its
# own SWAYSOCK, XDG_RUNTIME_DIR and a private Xvfb DISPLAY.
#
# This build of Sway creates an X11 backend whenever DISPLAY is set, and
# that backend renders into a window on that display -- pointing DISPLAY at
# the live session's XWayland would steal its focus, so Xvfb is required.
# If Xvfb is not on PATH the script re-execs itself inside
# `nix shell nixpkgs#xvfb`.
#
# No key injection is available, so this verifies binding enable/disable on
# focus changes; send_touch() itself is covered by
# test_waydroid_evolution_swipes.py.
#
# Usage: hosts/msi-modern/test-waydroid-swipes-sway.sh
set -euo pipefail

if ! command -v Xvfb > /dev/null 2>&1; then
  [[ -z "${WAYDROID_SWAY_TEST_XVFB:-}" ]] || {
    echo "Xvfb still unavailable inside nix shell; install nixpkgs#xvfb" >&2
    exit 1
  }
  WAYDROID_SWAY_TEST_XVFB=1 exec nix shell nixpkgs#xvfb --command "$0" "$@"
fi

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
daemon="$script_dir/waydroid-evolution-swipes.py"

current_sock="${SWAYSOCK:-}"
[[ -n "$current_sock" ]] || { echo "SWAYSOCK not set; run from the live session" >&2; exit 1; }

focused_snapshot() {
  SWAYSOCK="$1" swaymsg -r -t get_tree | python3 -c '
import json, sys
pending = [json.load(sys.stdin)]
while pending:
    node = pending.pop()
    if node.get("focused"):
        print(node.get("id"), node.get("app_id"), node.get("title"))
        sys.exit(0)
    pending.extend(node.get("nodes", []))
    pending.extend(node.get("floating_nodes", []))
print("none")
sys.exit(1)
'
}

before="$(focused_snapshot "$current_sock")"
echo "Current session focus before test: $before"

tmp="$(mktemp -d)"
display="wayland-1"
test_sock="$tmp/sway-test.sock"
daemon_log="$tmp/daemon.log"
sway_pid=""
daemon_pid=""
xvfb_pid=""
foot_pids=()

cleanup() {
  for pid in "${foot_pids[@]}"; do kill "$pid" 2>/dev/null || true; done
  [[ -z "$daemon_pid" ]] || kill "$daemon_pid" 2>/dev/null || true
  [[ -z "$sway_pid" ]] || kill "$sway_pid" 2>/dev/null || true
  [[ -z "$xvfb_pid" ]] || kill "$xvfb_pid" 2>/dev/null || true
  wait 2>/dev/null || true
  rm -rf "$tmp"
}
trap cleanup EXIT

# Private X server for sway's X11 backend (never the live DISPLAY).
x_display=""
for candidate in 99 98 97 96; do
  [[ -e "/tmp/.X11-unix/X$candidate" ]] || { x_display=":$candidate"; break; }
done
[[ -n "$x_display" ]] || { echo "No free X display number for Xvfb" >&2; exit 1; }
Xvfb "$x_display" -screen 0 1280x720x24 -nolisten tcp > "$tmp/xvfb.log" 2>&1 &
xvfb_pid=$!
for _ in $(seq 1 25); do
  [[ -S "/tmp/.X11-unix/X${x_display#:}" ]] && break
  sleep 0.2
done
[[ -S "/tmp/.X11-unix/X${x_display#:}" ]] || {
  echo "Xvfb $x_display did not start" >&2; cat "$tmp/xvfb.log" >&2; exit 1
}

# Do not set WAYLAND_DISPLAY for sway itself: that makes wlroots pick the
# nested Wayland backend. pixman: the live session's Vulkan renderer needs
# a DRM FD, which Xvfb does not provide.
printf 'output HEADLESS-1 mode 1280x720\n' > "$tmp/config"
env -u WAYLAND_DISPLAY DISPLAY="$x_display" \
  WLR_BACKEND=headless WLR_HEADLESS_OUTPUTS=1 WLR_RENDERER=pixman \
  XDG_RUNTIME_DIR="$tmp" SWAYSOCK="$test_sock" \
  sway -c "$tmp/config" > "$tmp/sway.log" 2>&1 &
sway_pid=$!

for _ in $(seq 1 50); do
  if SWAYSOCK="$test_sock" swaymsg -r -t get_tree > /dev/null 2>&1; then break; fi
  sleep 0.2
done
SWAYSOCK="$test_sock" swaymsg -r -t get_tree > /dev/null

# Stub waydroid/adb so the focus-gain pre-connect never touches the real
# container; this test only exercises Sway binding enable/disable.
mkdir -p "$tmp/bin"
for tool in waydroid adb; do
  printf '#!/bin/sh\nexit 1\n' > "$tmp/bin/$tool"
  chmod +x "$tmp/bin/$tool"
done

# Point the daemon at the test session only.
PATH="$tmp/bin:$PATH" \
  SWAYSOCK="$test_sock" WAYLAND_DISPLAY="$display" XDG_RUNTIME_DIR="$tmp" \
  python3 "$daemon" > "$daemon_log" 2>&1 &
daemon_pid=$!

wait_for_log() {
  for _ in $(seq 1 50); do
    if grep -q -- "$1" "$daemon_log" 2>/dev/null; then return 0; fi
    sleep 0.2
  done
  echo "Timed out waiting for log: $1" >&2
  cat "$daemon_log" >&2
  return 1
}

# Dummy Waydroid window in the test session (focus is changed only there).
env -u DISPLAY WAYLAND_DISPLAY="$display" XDG_RUNTIME_DIR="$tmp" \
  foot --app-id Waydroid --title Waydroid-test &
foot_pids+=($!)
wait_for_log "Waydroid Evolution keybindings enabled"
echo "PASS: bindings enabled when Waydroid window focused (test session)"
[[ "$(SWAYSOCK="$test_sock" swaymsg -r -t get_tree | python3 -c '
import json, sys
pending = [json.load(sys.stdin)]
while pending:
    node = pending.pop()
    if node.get("focused"):
        print(node.get("app_id") or "")
        break
    pending.extend(node.get("nodes", []))
    pending.extend(node.get("floating_nodes", []))
')" == "Waydroid" ]]

# Move focus to another window in the test session only.
env -u DISPLAY WAYLAND_DISPLAY="$display" XDG_RUNTIME_DIR="$tmp" \
  foot --app-id Other --title other-test &
foot_pids+=($!)
for _ in $(seq 1 50); do
  if SWAYSOCK="$test_sock" swaymsg -r -t get_tree | grep -q '"app_id": "Other"'; then break; fi
  sleep 0.2
done
SWAYSOCK="$test_sock" swaymsg -r '[app_id="Other"] focus'
wait_for_log "Waydroid Evolution keybindings disabled"
echo "PASS: bindings disabled when focus leaves Waydroid (test session)"

# Retry once or twice: the user may have moved focus themselves while the
# test ran, which is not the test's doing.
for _ in 1 2 3; do
  after="$(focused_snapshot "$current_sock")"
  echo "Current session focus after test: $after"
  [[ "$before" == "$after" ]] && break
  sleep 1
done
[[ "$before" == "$after" ]] || { echo "FAIL: current session focus changed" >&2; exit 1; }
echo "PASS: current session focus untouched"
