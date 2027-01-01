{constants, ...}: let
  dataDir = "/srv/pihole";
  cfg = constants.nas.pihole;
  lanIPv4Gateway = "192.168.1.1";
  # ULA prefix advertised by the LAN router.
  lanIPv6Prefix = "fde5:cd53:685e:78c::";
  lanIPv6Address = "${lanIPv6Prefix}200";
in {
  dockerCompose.pihole.composeText = ''
    name: pihole
    services:
      pihole:
        container_name: pihole
        image: pihole/pihole:latest
        environment:
          TZ: "Europe/Berlin"
          FTLCONF_webserver_api_password: "correct horse battery staple"
          FTLCONF_dns_listeningMode: "all"
          FTLCONF_misc_dnsmasq_lines: |-
            address=/ilma4.home.arpa/${constants.nas.lan-ip}
            host-record=${constants.nas.obsidian-livesync.host},${constants.nas.lan-ip}
            address=/habr.com/0.0.0.0
            address=/www.phoronix.com/0.0.0.0
        volumes:
          - "${dataDir}:/etc/pihole"
          # Uncomment if you’re migrating from v5 and need dnsmasq configs
          # - './etc-dnsmasq.d:/etc/dnsmasq.d'
        cap_add:
          - NET_ADMIN
          - SYS_TIME
          - SYS_NICE
        restart: unless-stopped
        networks:
          pihole_net:
            ipv4_address: ${cfg.lan-ip}
            ipv6_address: "${lanIPv6Address}"
          pihole_host:
            ipv4_address: ${cfg.host-ip}

    networks:
      # A second interface bypasses macvlan's isolation from the NAS host.
      pihole_host:
        driver: bridge
        x-podman.disable_dns: true
        driver_opts:
          no_default_route: "true"
        ipam:
          config:
            - subnet: ${cfg.host-subnet}
              gateway: ${cfg.host-gateway}
      pihole_net:
        driver: macvlan
        enable_ipv6: true
        driver_opts:
          parent: enp2s0
          # The LAN advertises an on-link IPv6 prefix, but no IPv6 default route.
          no_default_route: "true"
        x-podman.routes:
          - "0.0.0.0/0,${lanIPv4Gateway}"
        ipam:
          config:
            - subnet: 192.168.1.0/24
              gateway: ${lanIPv4Gateway}
              ip_range: ${cfg.lan-ip}/32
            - subnet: "${lanIPv6Prefix}/64"
              ip_range: "${lanIPv6Address}/128"

  '';

  systemd.tmpfiles.rules = [
    "d ${dataDir} 0755 root root -"
  ];
}
