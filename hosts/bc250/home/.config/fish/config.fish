source /usr/share/cachyos-fish-config/cachyos-config.fish

alias codex 'codex --yolo'

if status is-interactive
    if command systemctl is-active --quiet keychron-link-poll.service
        printf '%s\n' 'Keychron Link polling workaround is active.'
    else
        printf '%s\n' 'Keychron Link polling workaround is inactive.'
    end
    command "$HOME/.local/bin/bc250-s3-status"
end

# overwrite greeting
# potentially disabling fastfetch
#function fish_greeting
#    # smth smth
#end


# Start Sway automatically when logging in on tty1.
if status is-login; and status is-interactive; and test (tty) = /dev/tty1
    exec env WLR_RENDERER=vulkan sway
end
