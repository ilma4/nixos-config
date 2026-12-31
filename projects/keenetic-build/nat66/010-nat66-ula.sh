#!/bin/sh
[ -x /opt/bin/sh ] || exit 0
/opt/bin/sh /opt/etc/nat66.sh all
/opt/bin/sh /opt/etc/ula-lan-fix.sh
exit 0
