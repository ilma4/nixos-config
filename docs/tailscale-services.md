# HTTPS services through Tailscale

LAN and Tailscale clients use the same `https://<service>.ilma4.home.arpa` URLs
and the existing self-signed certificate. Each client must trust that certificate.
The resolver selects the address; neither client needs a route to the other network.

## Immich on Android

With Tailscale connected on the phone, use `https://nas.tail09544e.ts.net:9443`
as the Immich app's server URL. Tailscale Serve provides trusted HTTPS on this
port and proxies to a loopback-only Immich port on the NAS. This endpoint is
tailnet-only and does not use Pi-hole or the self-signed certificate. The
existing `https://immich.ilma4.home.arpa` Traefik route remains available.

After deploying the NAS, check `systemctl status immich-tailscale` and run
`curl --fail https://nas.tail09544e.ts.net:9443/api/server/ping` from a tailnet
client. It should return `{"res":"pong"}` without a TLS override.

## DNS and HTTPS paths

- LAN clients using Pi-hole directly (`192.168.1.200`) get `192.168.1.33`.
- With Tailscale DNS enabled, even at home, only `ilma4.home.arpa` queries go
  to `100.83.71.113` on TCP/UDP 53. The NAS's dnsmasq answers A queries for
  the zone and its subdomains directly with `100.83.71.113`. It has no
  upstream, does not depend on Pi-hole and refuses unrelated domains.
- On msi-modern, llama.cpp accepts TCP 8080 from localhost and `group:home`
  over Tailscale IPv4. SSH also accepts sources in `192.168.1.0/24` on any network.
- For ordinary DNS, msi-modern uses Pi-hole (`192.168.1.200`) then `1.1.1.1`
  if DHCP advertises Pi-hole, otherwise `1.1.1.1` then `8.8.8.8`. NetworkManager applies
  this per active Wi-Fi/Ethernet connection with an IPv4 gateway, without
  editing saved profiles. Explicit DNS settings in a profile take precedence.
  On captive portals that require a local DNS server, set it in the profile
  and reconnect. IPv6-only links keep their network's DNS.
- Podman publishes Traefik on ports 80/443 at both addresses. The NAS firewall
  accepts those forwarded connections from the home LAN and Tailscale, not
  arbitrary tailnet forwarding. No LAN subnet is advertised or approved.
- qBittorrent's LAN authentication bypass applies to direct LAN requests only.
  Expect a login over Tailscale even at home. Matrix (8443) and Immich (9443)
  keep their separate Tailscale Serve endpoints.

## Migration from the advertised /23

Use a direct LAN or MagicDNS SSH connection, not a homelab URL. Split DNS
can be unavailable between the Terraform apply and the NAS switch.

1. Check the NAS address with `tailscale ip -4` on the NAS. If it changed,
   update `constants.nix`, `infra/tailscale/main.tf` and the policy aliases.
2. Review the [Terraform plan](../infra/tailscale/README.md): expect no NAS
   route approvals, a new split nameserver, and DNS grants to the NAS instead
   of the LAN. Apply it, then switch the NAS to start dnsmasq and withdraw
   the advertisement. The coordinated deploy runs Terraform before the NAS.
3. Switch msi-modern to remove the table 5000 override and stop accepting
   subnet routes. Other clients need Tailscale DNS, not subnet routing.
   Reconnect clients or clear stale resolver caches if necessary.

## Verify after deployment

- On the NAS check `systemctl is-active dnsmasq`. Separately, check LAN DNS
  from a LAN client: `dig @192.168.1.200 dashboard.ilma4.home.arpa A` should
  return `192.168.1.33`.
- On msi-modern, check `nmcli -f GENERAL.DEVICE,IP4.DNS,IP6.DNS device show`
  at home and away. Check `tailscale dns status` for the split domain and
  absence of a tailnet-wide default resolver.
- From a tailnet client run `dig @100.83.71.113 dashboard.ilma4.home.arpa A`
  and repeat with `+tcp`. Expect `100.83.71.113`. Check the OS resolver too:
  `getent ahostsv4 dashboard.ilma4.home.arpa` on Linux or
  `dscacheutil -q host -a name dashboard.ilma4.home.arpa` on macOS.
- Run `curl -fsS -o /dev/null https://dashboard.ilma4.home.arpa/` from outside
  the LAN and at home. With Tailscale disabled at home, expect the same URL
  to work via LAN DNS and `192.168.1.33`.
- On msi-modern, `ip -4 rule` should have no priority 5000 override and
  `ip -4 route show table 52` should not contain `192.168.0.0/23`.
