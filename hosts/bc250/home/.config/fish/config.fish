# Dropbear doesn't run pam_systemd. Reuse the local session's user bus.
if set -q SSH_CONNECTION; and not set -q XDG_RUNTIME_DIR
    set -l runtime /run/user/(id -u)
    if test -S "$runtime/bus"
        set -gx XDG_RUNTIME_DIR "$runtime"
    end
end

source /usr/share/cachyos-fish-config/cachyos-config.fish

alias codex 'codex --yolo'

if status is-interactive
    if command systemctl is-active --quiet keychron-link-poll.service
        printf '%s\n' 'Keychron Link polling workaround is active.'
    else
        printf '%s\n' 'Keychron Link polling workaround is inactive.'
    end
end

# overwrite greeting
# potentially disabling fastfetch
#function fish_greeting
#    # smth smth
#end


# Start Sway automatically when logging in on tty1.
if status is-login; and status is-interactive; and test (tty) = /dev/tty1
    exec env WLR_RENDERER=vulkan WLR_VK_SHARED_BLEND=1 WLR_VK_FSR=1 WLR_VK_FSR_DIRECT=1 sway
end
