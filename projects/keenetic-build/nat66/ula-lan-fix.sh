#!/bin/sh
# KeeneticOS >=4.0 advertises ULA prefixes with AdvDefaultLifetime 0.
# Restore a default router lifetime for a ULA-only LAN so NAT66 can be used.
# Also keep return routes for ULA prefixes advertised by other LAN routers.
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
config=/opt/etc/nat66.conf
LAN=br0
ULA_ROUTES=
[ -r "$config" ] && . "$config"
: "${LAN:=br0}"
for prefix in $ULA_ROUTES; do
    ip -6 route replace "$prefix" dev "$LAN" 2>/dev/null || true
done
conf=/var/run/radvd.conf
if [ -f "$conf" ] && grep -q 'AdvDefaultLifetime 0;' "$conf"; then
    sed -i 's/AdvDefaultLifetime 0;/AdvDefaultLifetime 1800;/' "$conf"
    pid=$(cat /var/run/radvd.pid 2>/dev/null)
    [ -n "$pid" ] && kill -HUP "$pid" 2>/dev/null
fi
exit 0
