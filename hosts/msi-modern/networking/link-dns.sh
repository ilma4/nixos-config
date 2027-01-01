set -euo pipefail
export LC_ALL=C

home_dns=$1
shift

# Only change active Wi-Fi and Ethernet links. The saved profile remains
# authoritative, including when a user explicitly disables automatic DNS.
while IFS=: read -r iface type uuid; do
  case "$type" in
    802-3-ethernet|802-11-wireless) ;;
    *) continue ;;
  esac

  # Neither resolver is reachable on an IPv6-only link.
  gateway=$(nmcli -g IP4.GATEWAY device show "$iface") || continue
  [[ -n $gateway ]] || continue

  mapfile -t profile < <(nmcli -g ipv4.dns,ipv6.dns,ipv4.ignore-auto-dns,ipv6.ignore-auto-dns connection show uuid "$uuid")
  [[ ${#profile[@]} == 4 && -z ${profile[0]} && -z ${profile[1]} ]] || continue
  [[ ${profile[2]} == no && ${profile[3]} == no ]] || continue

  resolver=1.1.1.1
  for verified in "$@"; do
    if [[ $verified == "$iface" ]]; then resolver=$home_dns; fi
  done

  # Reapplying changes can itself trigger the dispatcher. Do nothing if
  # this is already the only resolver, including on periodic refreshes.
  current=$(nmcli -g IP4.DNS,IP6.DNS device show "$iface") || continue
  [[ $current != "$resolver" ]] || continue
  nmcli device modify "$iface" ipv4.dns "$resolver" \
    ipv4.ignore-auto-dns yes ipv6.ignore-auto-dns yes ||
    echo "Failed to update DNS on $iface; will retry on refresh" >&2
done < <(nmcli -t -f DEVICE,TYPE,UUID connection show --active)
