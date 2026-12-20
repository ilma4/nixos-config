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
set -- wine ./sekiro.exe "$@"
# The Unix driver uses Wine's private ABI. After a Wine upgrade, use
# stock Wine until the matching driver is packaged.
if [ "${SEKIRO_SOLID_WINDOW:-1}" = 1 ]; then
    driver="/usr/lib/winewayland-solid-window/$(wine --version)/winewayland.so"
    stock=/usr/lib/wine/x86_64-unix/winewayland.so
    if [ -f "$driver" ] && [ -f "$stock" ]; then
        set -- bwrap --dev-bind / / --ro-bind "$driver" "$stock" "$@"
    else
        echo "Sekiro: no matching solid-window driver; using stock Wine" >&2
    fi
fi
exec flock -n -o "$XDG_RUNTIME_DIR/sekiro.lock" "$@"
