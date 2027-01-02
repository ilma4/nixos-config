set -euo pipefail
export LC_ALL=C

home_dns=$1
iface=$2
[[ -n ${IP4_GATEWAY:-} && -n ${CONNECTION_UUID:-} ]] || exit 0

# Only override automatic DNS on physical links, never saved DNS preferences.
mapfile -t profile < <(nmcli -g connection.type,ipv4.dns,ipv6.dns,ipv4.ignore-auto-dns,ipv6.ignore-auto-dns connection show uuid "$CONNECTION_UUID")
[[ ${#profile[@]} == 5 ]] || exit 0
case "${profile[0]}" in
  802-3-ethernet|802-11-wireless) ;;
  *) exit 0 ;;
esac
[[ -z ${profile[1]} && -z ${profile[2]} && ${profile[3]} == no && ${profile[4]} == no ]] || exit 0

# Read the lease, not the current resolver list (which we may have replaced).
case " ${DHCP4_DOMAIN_NAME_SERVERS:-} " in
  *" $home_dns "*) dns="$home_dns,1.1.1.1" ;;
  *) dns="1.1.1.1,8.8.8.8" ;;
esac

# A queued event can outlive its connection. Modify only the active link.
[[ $(nmcli -g GENERAL.CON-UUID device show "$iface") == "$CONNECTION_UUID" ]] || exit 0
nmcli device modify "$iface" ipv4.dns "$dns" \
  ipv4.ignore-auto-dns yes ipv6.ignore-auto-dns yes
