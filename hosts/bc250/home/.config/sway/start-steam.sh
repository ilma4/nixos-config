#!/bin/sh
set -eu

# Wait here instead of blocking boot on network-online.target.
/usr/lib/systemd/systemd-networkd-wait-online \
    --any --operational-state=routable --timeout=0

# DNS readiness checks through networkd require elevated permissions.
until getent ahosts store.steampowered.com >/dev/null 2>&1; do
    sleep 2
done

exec steam "$@"
