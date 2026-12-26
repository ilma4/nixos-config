#!/bin/sh
# Disable/enable the Application Traffic Analyser on a Keenetic router.
#
# Run on the router itself, as root (e.g. via the SSH root shell):
#   traffic-analyzer.sh disable|enable|status
#
# The analyser is fed by the ntce (traffic classification / DPI) engine.
# Disabling it is a saved configuration change, not a firmware update:
#   no ntce qos enable   - stop classification/prioritisation feeding it
#   ntce stats disable   - stop the statistics collector behind the charts
#   no service ntce      - stop the engine (resets collected data)
# then "system configuration save" so it survives a reboot.
# QoS category priorities and ntce upstream rate-limits are left in the
# configuration, inert while the service is off, so enable restores them.
#
# Verify with RCI GETs only: "ndmc -c 'service ntce'" is a setter, not a
# probe -- it (re)enables the service.
set -eu

rci_get() {
    wget -qO- "http://127.0.0.1:79/rci/$1"
}

ndmc_cmd() {
    # Tolerate "already in that state" errors; verification below decides.
    ndmc -c "$1" >/dev/null 2>&1 || true
}

verify_disabled() {
    [ "$(rci_get service/ntce)" = false ] || return 1
    rci_get ntce/stats | grep -q '"disable": true' || return 1
    ! rci_get ntce/qos | grep -q '"enable"' || return 1
}

verify_enabled() {
    [ "$(rci_get service/ntce)" = true ] || return 1
    rci_get ntce/qos | grep -q '"enable": true' || return 1
    ! rci_get ntce/stats | grep -q '"disable": true' || return 1
}

save() {
    ndmc -c "system configuration save" >/dev/null 2>&1
    sleep 2
}

case "${1:-}" in
    disable)
        ndmc_cmd "no ntce qos enable"
        ndmc_cmd "ntce stats disable"
        ndmc_cmd "no service ntce"
        save
        if verify_disabled; then
            echo "Application Traffic Analyser disabled and saved."
        else
            echo "Verification failed: ntce is not fully disabled." >&2
            exit 1
        fi
        ;;
    enable)
        ndmc_cmd "service ntce"
        ndmc_cmd "ntce qos enable"
        ndmc_cmd "ntce stats no disable"
        save
        if verify_enabled; then
            echo "Application Traffic Analyser enabled and saved."
        else
            echo "Verification failed: ntce is not fully enabled." >&2
            exit 1
        fi
        ;;
    status)
        printf 'service/ntce: %s\n' "$(rci_get service/ntce)"
        printf 'ntce/stats: %s\n' "$(rci_get ntce/stats | tr '\n' ' ')"
        if rci_get ntce/qos | grep -q '"enable": true'; then
            echo "ntce/qos: enabled"
        else
            echo "ntce/qos: disabled"
        fi
        ;;
    *)
        echo "Usage: $0 disable|enable|status" >&2
        exit 2
        ;;
esac
