#!/bin/sh
set -eu

export WINEPREFIX="$HOME/Games/sekiro"
export LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8

if [ -z "${SWAYSOCK:-}" ] || [ -z "${DISPLAY:-}" ]; then
    session=$(systemctl --user show-environment)
    export SWAYSOCK="${SWAYSOCK:-$(printf '%s\n' "$session" | sed -n 's/^SWAYSOCK=//p')}"
    export DISPLAY="${DISPLAY:-$(printf '%s\n' "$session" | sed -n 's/^DISPLAY=//p')}"
fi
: "${SWAYSOCK:?Sway is not running}" "${DISPLAY:?Xwayland is not running}"

cd "$WINEPREFIX/drive_c/Games/Sekiro"
# Keep the physical mode at 4K but give fullscreen Xwayland a 1440p desktop.
# Without this DXVK recreates its swapchain at 4K on entering fullscreen.
exec 9>"$XDG_RUNTIME_DIR/sekiro-scale.lock"
flock -n 9 || exit 1
outputs=$(swaymsg -rt get_outputs)
output=$(printf '%s\n' "$outputs" | jq -er '
    .[] | select(.focused and .current_mode.width == 3840 and .current_mode.height == 2160)
    | .name') || { echo "Focus the 4K output before starting Sekiro" >&2; exit 1; }
scale=$(printf '%s\n' "$outputs" | jq -er '.[] | select(.focused) | .scale')
if [ "$scale" != 1.5 ]; then
    trap 'swaymsg -q output "$output" scale "$scale"' EXIT
    trap 'exit 1' HUP INT TERM
    swaymsg -q output "$output" scale 1.5
fi

MANGOHUD=1 wine ./sekiro.exe "$@" 9>&-
