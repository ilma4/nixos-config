#!/bin/sh
set -eu

export WINEPREFIX="$HOME/Games/sekiro"
export LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8

if [ -z "${WAYLAND_DISPLAY:-}" ]; then
    session=$(systemctl --user show-environment)
    export WAYLAND_DISPLAY="$(printf '%s\n' "$session" | sed -n 's/^WAYLAND_DISPLAY=//p')"
fi
: "${WAYLAND_DISPLAY:?Wayland is not running}"
# Wine prefers X11 when both displays are available. Native Wayland
# preserves the fullscreen 1440p swapchain without rescaling the desktop.
unset DISPLAY

cd "$WINEPREFIX/drive_c/Games/Sekiro"
export MANGOHUD=1
exec flock -n -o "$XDG_RUNTIME_DIR/sekiro.lock" wine ./sekiro.exe "$@"
