#!/bin/sh
keychron_device=/dev/input/by-id/usb-Keychron_Keychron_Link-if01-event-joystick

printf '%s\n' '{"version":1}' '[' '[]'
previous=
ticks=0
while :; do
    hdr=$(swaymsg -t get_outputs -r 2>/dev/null | jq -r '
        [.[] | select(.active)] |
        if length == 0 then "HDR: N/A"
        elif length == 1 then
            "HDR: " + (if .[0].hdr == true then "ON" elif .[0].hdr == false then "OFF" else "N/A" end)
        else
            map(.name + " HDR: " + (if .hdr == true then "ON" elif .hdr == false then "OFF" else "N/A" end)) | join(" | ")
        end
    ' 2>/dev/null)

    if [ ! -e "$keychron_device" ]; then
        keychron='Keychron polling: disconnected'
        keychron_color='#a0a0a0'
    elif systemctl is-active --quiet keychron-link-poll.service; then
        keychron='Keychron polling: ON'
        keychron_color='#a6e3a1'
    else
        keychron='Keychron polling: OFF'
        keychron_color='#f38ba8'
    fi

    line=$(jq -cnr \
        --arg hdr "${hdr:-HDR: N/A}" \
        --arg keychron "$keychron" \
        --arg keychron_color "$keychron_color" \
        --arg kernel "$(/usr/local/libexec/bc250-hibernate bar)" \
        --arg clock "$(date +'%Y-%m-%d %H:%M')" \
        '"," + ([
            {name: "hdr", full_text: $hdr},
            {name: "keychron", full_text: $keychron, color: $keychron_color},
            (if $kernel != "" then
                {name: "bc250-kernel-update", full_text: $kernel, color: "#f9e2af"}
            else empty end),
            {name: "clock", full_text: $clock}
        ] | tojson)') || exit

    # Redrawing every second keeps large Vulkan staging buffers alive.
    # Leave more than wlroots' 10s idle timeout between unchanged frames.
    ticks=$((ticks + 1))
    if [ "$line" != "$previous" ] || [ "$ticks" -ge 15 ]; then
        printf '%s\n' "$line" || exit
        previous=$line
        ticks=0
    fi
    sleep 1
done
