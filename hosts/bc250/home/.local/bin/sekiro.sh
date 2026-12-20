#!/bin/sh
set -eu

export WINEPREFIX="$HOME/Games/sekiro"
export LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8

if [ -z "${WAYLAND_DISPLAY:-}" ]; then
    WAYLAND_DISPLAY=$(systemctl --user show-environment 2>/dev/null | sed -n 's/^WAYLAND_DISPLAY=//p')
    export WAYLAND_DISPLAY
fi

cd "$WINEPREFIX/drive_c/Games/Sekiro"
unset MANGOHUD
# Keep FSR without allocating a second pool of 4K buffers.
export gamescope_upscale_preemptive="${gamescope_upscale_preemptive:-false}"
exec /usr/bin/gamescope --backend wayland \
    -w 2560 -h 1440 -W 3840 -H 2160 -f -F fsr \
    --force-grab-cursor --adaptive-sync --mangoapp \
    -- wine ./sekiro.exe "$@"
