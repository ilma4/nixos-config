# NAT66 hooks

The hooks apply IPv6 MASQUERADE for a configured LAN prefix and uplink, allow
the corresponding forwarding in NDM’s forwarding chain, and restore the IPv6
default router lifetime that KeeneticOS 4.0 and newer suppress for ULA-only
LAN prefixes.

## Keenetic prerequisites

1. Configure a local ULA prefix and save the configuration:

   ```text
   /bin/ndmc -c "ipv6 local-prefix default"
   /bin/ndmc -c "system configuration save"
   ```

   `ipv6 local-prefix default` enables a persistent device-derived `/48` ULA
   prefix (on the KN-3012 in this repository it produced
   `fdf4:ae3b:c1be::/48`, which NDM slices into
   `fdf4:ae3b:c1be::/64` for the Default subnet). Verify it with
   `/bin/ndmc -c "show ipv6 prefixes"`. A static `/48` such as
   `ipv6 local-prefix fdf4:ae3b:c1be::/48` can be used instead, but check
   that it appears in `show running-config` and survives a reboot before
   relying on it.

2. The WAN interface must have a working IPv6 address/default route (SLAAC or
   DHCPv6-PD). On a WISP/uplink with a global WAN address but no delegated
   prefix, NAT66 provides IPv6 Internet access for the ULA LAN.

3. KeeneticOS 4.0 changed ULA announcements to `global: no` and radvd gets
   `AdvDefaultLifetime 0`, so clients configure ULA addresses but no default
   IPv6 route. `ula-lan-fix.sh` patches `/var/run/radvd.conf` to
   `AdvDefaultLifetime 1800` and reloads radvd with `SIGHUP`. The `initrc`
   starts a small 5-second watcher because NDM regenerates radvd.conf when
   prefixes or interfaces change. The NDM `ifip6changed.d` hook also invokes
   the helper immediately after an IPv6 address/prefix change.

## Router layout

On the router with OPKG storage initialized, these are the file locations:

| Source | Router path |
| --- | --- |
| Local NAT66/ULA settings | `/opt/etc/nat66.conf` |
| `nat66.sh` | `/opt/etc/nat66.sh` |
| `ula-lan-fix.sh` | `/opt/etc/ula-lan-fix.sh` |
| `initrc` | `/opt/etc/initrc` |
| `010-nat66.sh` | `/opt/etc/ndm/netfilter.d/010-nat66.sh` |
| `010-nat66-ula.sh` | `/opt/etc/ndm/ifip6changed.d/010-nat66-ula.sh` |
| `sh-wrapper` | `/opt/bin/sh` |

`nat66.conf` supports:

```sh
LAN_PREFIX=fd00::/8       # ULA sources translated out WAN
LAN=br0                   # LAN bridge
WAN=apclii0               # WAN interface (SLAAC address source)
ULA_ROUTES=""             # extra ULA prefixes needing return routes
```

Using `LAN_PREFIX=fd00::/8` translates any ULA source on `br0`, which helps
when another router on the LAN also advertises a ULA prefix and a client
selects that source address. Add those extra ULA prefixes to `ULA_ROUTES`
(space-separated, e.g. `fde5:cd53:685e:78c::/64`); the helper runs
`ip -6 route replace <prefix> dev <LAN>` so NAT66 reply traffic can be routed
back to the LAN client.

The `initrc` applies the rules when OPKG storage mounts and starts the radvd
watcher. The netfilter hook reapplies rules after a native IPv6 table rebuild.
The `ifip6changed` hook reapplies NAT66/ULA fixes after NDM IPv6 changes. The
shell wrapper invokes BusyBox by its `ash` name. If the router has an existing
OPKG startup script, integrate the NAT66 and watcher calls into it so existing
hooks still run.
